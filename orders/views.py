from __future__ import annotations

from django.http import HttpResponse
from rest_framework import request
import stripe
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.views import View

from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response

from accounts.models import VendorProfile
from products.models import ProductVariant

from .models import (
    Cart, CartItem, CommissionRecord, Order, OrderItem,
    Payment, PayoutRequest, PayoutItem, Shipment,
)
from .serializers import (
    CartItemSerializer, CartSerializer,
    CheckoutSerializer, CommissionSerializer,
    OrderItemSerializer, OrderSerializer,
    PaymentSerializer, PayoutSerializer,
    ShipmentSerializer, _resolve_vendor,
)
from .tasks import (
    send_order_confirmation_email,
    send_vendor_new_order_notification,
    send_order_status_update_email,
    send_order_cancelled_email,
    process_stripe_refund,
)

stripe.api_key = settings.STRIPE_SECRET_KEY

ALLOWED_CUSTOMER_CANCELLATION_STATUSES = {Order.Status.PENDING, Order.Status.CONFIRMED}

VENDOR_STATUS_TRANSITIONS: dict[str, set[str]] = {
    Order.Status.PENDING:    {Order.Status.CONFIRMED, Order.Status.CANCELLED},
    Order.Status.CONFIRMED:  {Order.Status.SHIPPED},
    Order.Status.SHIPPED:    {Order.Status.DELIVERED},
    Order.Status.DELIVERED:  set(),
    Order.Status.CANCELLED:  set(),
    Order.Status.REFUNDED:   set(),
}


class CartViewSet(viewsets.GenericViewSet):
    serializer_class = CartSerializer
    permission_classes = [IsAuthenticated]

    def _get_or_create_cart(self) -> Cart:
        cart, _ = Cart.objects.get_or_create(user=self.request.user)
        return cart

    def list(self, request: Request, *args, **kwargs) -> Response:
        cart = self._get_or_create_cart()
        serializer = self.get_serializer(cart)
        return Response(serializer.data)

    @action(detail=False, methods=['delete'], url_path='clear')
    def clear(self, request: Request) -> Response:
        cart = self._get_or_create_cart()
        cart.items.all().delete()
        return Response({'detail': 'Cart cleared.'}, status=status.HTTP_204_NO_CONTENT)


class CartItemViewSet(viewsets.ModelViewSet):
    serializer_class = CartItemSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def get_queryset(self):
        return (
            CartItem.objects
            .select_related('cart', 'variant', 'variant__product')  # ✅ added variant__product
            .prefetch_related('variant__product__images')           # ✅ for thumbnail
            .filter(cart__user=self.request.user)
        )

    # def get_queryset(self):
    #     return Cart.objects.prefetch_related(
    #         'items__variant__product',
    #         'items__variant__product__images',
    #     ).filter(user=self.request.user)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        cart, _ = Cart.objects.get_or_create(user=request.user)
        variant = serializer.validated_data['variant']
        quantity = serializer.validated_data.get('quantity', 1)

        # Check if item already exists → update quantity instead
        item, created = CartItem.objects.get_or_create(
            cart=cart,
            variant=variant,
            product=variant.product,   # ✅ product set from variant
            defaults={'quantity': quantity}
        )

        if not created:
            # Item exists → increment quantity
            item.quantity += quantity
            item.save(update_fields=['quantity', 'updated_at'])

        out_serializer = self.get_serializer(item, context={'request': request})
        status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(out_serializer.data, status=status_code)

    def partial_update(self, request: Request, *args, **kwargs) -> Response:
        item = self.get_object()
        serializer = self.get_serializer(item, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(self.get_serializer(item).data)


class OrderViewSet(viewsets.ModelViewSet):
    serializer_class = OrderSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ['get', 'post', 'patch', 'head', 'options']

    def get_queryset(self):
        user = self.request.user
        role = getattr(user, 'role', None)

        qs = (
            Order.objects
            .select_related('user', 'shipping_address')
            .prefetch_related(
                'items__product_variant__product',
                'items__vendor',
                'items__commission',
                'payment',
            )
        )

        if role == 'admin':
            return qs.all()

        if role == 'vendor':
            try:
                vendor_profile = user.vendor_profile
            except VendorProfile.DoesNotExist:
                return qs.none()
            return qs.filter(items__vendor=vendor_profile).distinct()

        return qs.filter(user=user)

    @action(detail=False, methods=['post'], url_path='checkout')
    def checkout(self, request: Request) -> Response:
        serializer = CheckoutSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        try:
            with transaction.atomic():
                cart: Cart = serializer.validated_data['cart']
                shipping_address = serializer.validated_data['shipping_address']

                cart_items = list(
                    cart.items
                    .select_related('product_variant__product__vendor__vendor_profile')
                    .all()
                )

                subtotal = sum(i.quantity * i.product_variant.price for i in cart_items)
                shipping_fee = self._calculate_shipping_fee(cart_items)
                total = subtotal + shipping_fee

                order = Order.objects.create(
                    user=request.user,
                    shipping_address=shipping_address,
                    subtotal=subtotal,
                    shipping_fee=shipping_fee,
                    total_amount=total,
                    status=Order.Status.PENDING,
                    payment_status=Order.PaymentStatus.UNPAID,
                )

                for cart_item in cart_items:
                    variant = cart_item.product_variant

                    # Atomic stock decrement — prevents race conditions.
                    updated = (
                        ProductVariant.objects
                        .filter(pk=variant.pk, stock__gte=cart_item.quantity)
                        .update(stock=F('stock') - cart_item.quantity)
                    )
                    if not updated:
                        raise transaction.TransactionManagementError(
                            f"Insufficient stock for '{variant.variant_name}'. Please update your cart."
                        )

                    vendor = _resolve_vendor(variant)
                    unit_price = variant.price
                    line_total = unit_price * cart_item.quantity

                    order_item = OrderItem.objects.create(
                        order=order,
                        product_variant=variant,
                        vendor=vendor,
                        quantity=cart_item.quantity,
                        unit_price=unit_price,
                        line_total=line_total,
                        status=OrderItem.Status.PENDING,
                    )

                    rate = vendor.commission_rate
                    commission_amount = (line_total * rate / Decimal('100')).quantize(Decimal('0.01'))
                    net_amount = line_total - commission_amount

                    CommissionRecord.objects.create(
                        vendor=vendor,
                        order_item=order_item,
                        gross_amount=line_total,
                        commission_rate=rate,
                        commission_amount=commission_amount,
                        net_amount=net_amount,
                        status=CommissionRecord.Status.PENDING,
                    )

                payment, intent = PaymentViewSet._create_or_retrieve_payment_intent(order, request.user.id)
                cart.items.all().delete()
        except stripe.error.StripeError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

        send_order_confirmation_email.delay(order.id)

        vendor_ids = list(
            OrderItem.objects
            .filter(order=order)
            .values_list('vendor_id', flat=True)
            .distinct()
        )
        for vendor_id in vendor_ids:
            send_vendor_new_order_notification.delay(order.id, vendor_id)

        return Response({
            'order': OrderSerializer(order, context={'request': request}).data,
            **PaymentViewSet._serialize_intent_payload(payment=payment, intent=intent),
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request: Request, pk=None) -> Response:
        order = self.get_object()

        if order.status not in ALLOWED_BUYER_CANCELLATION_STATUSES:
            return Response(
                {'detail': 'Only pending or confirmed orders can be cancelled.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            for item in order.items.select_related('product_variant').all():
                ProductVariant.objects.filter(pk=item.product_variant_id).update(
                    stock=F('stock') + item.quantity
                )
                item.status = OrderItem.Status.CANCELLED
                item.save(update_fields=['status'])

                commission = getattr(item, 'commission', None)
                if commission:
                    commission.status = Commission.Status.PENDING
                    commission.save(update_fields=['status'])

            order.status = Order.Status.CANCELLED
            order.save(update_fields=['status'])

        send_order_cancelled_email.delay(order.id)

        payment = getattr(order, 'payment', None)
        if payment and payment.status == Payment.Status.PAID:
            process_stripe_refund.delay(order.id)

        return Response(OrderSerializer(order, context={'request': request}).data)

    @action(detail=True, methods=['patch'], url_path='update-status')
    def update_status(self, request: Request, pk=None) -> Response:
        order = self.get_object()
        user = request.user
        role = getattr(user, 'role', None)

        new_status = request.data.get('status')
        if not new_status:
            return Response({'detail': 'status is required.'}, status=status.HTTP_400_BAD_REQUEST)

        allowed_next = VENDOR_STATUS_TRANSITIONS.get(order.status, set())
        if new_status not in allowed_next:
            return Response(
                {'detail': f"Cannot transition from '{order.status}' to '{new_status}'."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if role == 'vendor':
            try:
                vendor_profile = user.vendor_profile
            except VendorProfile.DoesNotExist:
                return Response({'detail': 'Vendor profile not found.'}, status=status.HTTP_403_FORBIDDEN)

            owns_any_item = order.items.filter(vendor=vendor_profile).exists()
            if not owns_any_item:
                return Response({'detail': 'You do not have items in this order.'}, status=status.HTTP_403_FORBIDDEN)

        elif role != 'admin':
            return Response({'detail': 'Permission denied.'}, status=status.HTTP_403_FORBIDDEN)

        order.status = new_status
        order.save(update_fields=['status'])

        send_order_status_update_email.delay(order.id)

        return Response(OrderSerializer(order, context={'request': request}).data)

    def create(self, request: Request, *args, **kwargs) -> Response:
        return Response(
            {'detail': 'Use POST /orders/checkout/ to place an order.'},
            status=status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    def partial_update(self, request: Request, *args, **kwargs) -> Response:
        order = self.get_object()

        if order.status != Order.Status.PENDING:
            return Response(
                {'detail': 'Only pending orders can be edited.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed = {'shipping_address'}
        data = {k: v for k, v in request.data.items() if k in allowed}

        serializer = self.get_serializer(order, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(self.get_serializer(order).data)

    @staticmethod
    def _calculate_shipping_fee(cart_items) -> Decimal:
        seen_vendors: set[int] = set()
        total_fee = Decimal('0')

        for item in cart_items:
            vendor = _resolve_vendor(item.product_variant)
            if vendor is None or vendor.id in seen_vendors:
                continue
            seen_vendors.add(vendor.id)
            fee = getattr(vendor, 'shipping_fee', Decimal('0')) or Decimal('0')
            total_fee += fee

        return total_fee


class OrderItemViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = OrderItemSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        role = getattr(user, 'role', None)

        qs = (
            OrderItem.objects
            .select_related('order', 'product_variant', 'vendor')
            .prefetch_related('commission')
        )

        if role == 'admin':
            return qs.all()

        if role == 'vendor':
            try:
                return qs.filter(vendor=user.vendor_profile)
            except VendorProfile.DoesNotExist:
                return qs.none()

        return qs.filter(order__user=user)


class ShipmentViewSet(viewsets.ModelViewSet):
    serializer_class = ShipmentSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ['get', 'post', 'patch', 'head', 'options']

    def get_queryset(self):
        user = self.request.user
        role = getattr(user, 'role', None)

        qs = Shipment.objects.select_related(
            'order__user',          # ✅ fixed: was order__order__user
        ).prefetch_related(
            'order__items__vendor', # ✅ vendor lives on OrderItem, not Order
        )

        if role == 'admin':
            return qs.all()

        if role == 'vendor':
            try:
                return qs.filter(order__vendor=user.vendor_profile)
            except VendorProfile.DoesNotExist:
                return qs.none()

        return qs.filter(order__user=user)

    def perform_create(self, serializer) -> None:
        order = serializer.validated_data['order']
        user = self.request.user
        role = getattr(user, 'role', None)

        if role == 'vendor':
            try:
                vendor_profile = user.vendor_profile
            except VendorProfile.DoesNotExist:
                from rest_framework.exceptions import PermissionDenied
                raise PermissionDenied('Vendor profile not found.')

            # if order.vendor_id != vendor_profile.id:
            #     from rest_framework.exceptions import PermissionDenied
            #     raise PermissionDenied('You can only create shipments for your own orders.')
            
            if not order.items.filter(vendor=vendor_profile).exists():
                raise PermissionDenied('You can only create shipments for your own orders.')


        serializer.save()


class PaymentViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PaymentSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        role = getattr(user, 'role', None)

        qs = Payment.objects.select_related('order__user')

        if role == 'admin':
            return qs.all()

        return qs.filter(order__user=user)

    @staticmethod
    def _serialize_intent_payload(*, payment: Payment, intent: dict) -> dict:
        return {
            'client_secret': intent.client_secret,
            'payment_id': payment.id,
            'payment_intent_id': intent.id,
            'amount': intent.amount,
            'currency': intent.currency,
            'order_id': payment.order_id,
        }

    @staticmethod
    def _create_or_retrieve_payment_intent(order: Order, user_id: int) -> tuple[Payment, dict]:
        existing_payment = getattr(order, 'payment', None)

        if existing_payment and existing_payment.payment_intent_id:
            try:
                intent = stripe.PaymentIntent.retrieve(existing_payment.payment_intent_id)
                existing_payment.amount = order.total_amount
                existing_payment.gateway = Payment.Gateway.STRIPE
                existing_payment.save(update_fields=['amount', 'gateway'])
                return existing_payment, intent
            except stripe.error.StripeError:
                pass

        amount_cents = int(order.total_amount * 100)
        intent = stripe.PaymentIntent.create(
            amount=amount_cents,
            currency='usd',
            automatic_payment_methods={'enabled': True},
            metadata={
                'order_id': str(order.id),
                'user_id': str(user_id),
            },
        )

        payment, _ = Payment.objects.update_or_create(
            order=order,
            defaults={
                'gateway': Payment.Gateway.STRIPE,
                'amount': order.total_amount,
                'payment_intent_id': intent.id,
                'status': Payment.Status.PENDING,
            },
        )
        return payment, intent

    @staticmethod
    def _stripe_value(obj, key: str, default=None):
        if obj is None:
            return default
        if isinstance(obj, dict):
            return obj.get(key, default)
        try:
            return obj[key]
        except (TypeError, KeyError, IndexError, AttributeError):
            return getattr(obj, key, default)

    @action(detail=False, methods=['post'], url_path='create-intent')
    def create_payment_intent(self, request: Request) -> Response:
        order_id = request.data.get('order_id')
        if not order_id:
            return Response({'detail': 'order_id is required.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            order = Order.objects.select_related('user').get(pk=order_id, user=request.user)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        if order.payment_status == Order.PaymentStatus.PAID:
            return Response({'detail': 'Order is already paid.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            payment, intent = self._create_or_retrieve_payment_intent(order, request.user.id)
        except stripe.error.StripeError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

        return Response(self._serialize_intent_payload(payment=payment, intent=intent))

    @staticmethod
    def _handle_payment_succeeded(intent: dict) -> None:
        intent_id = PaymentViewSet._stripe_value(intent, 'id')
        metadata = PaymentViewSet._stripe_value(intent, 'metadata', {}) or {}
        order_id = PaymentViewSet._stripe_value(metadata, 'order_id')

        payment = Payment.objects.select_related('order').filter(payment_intent_id=intent_id).first()
        if payment is None and order_id:
            payment = Payment.objects.select_related('order').filter(order_id=order_id).first()

        if payment is None:
            return

        with transaction.atomic():
            payment_updates: list[str] = []
            if payment.payment_intent_id != intent_id:
                payment.payment_intent_id = intent_id
                payment_updates.append('payment_intent_id')

            if payment.status != Payment.Status.PAID:
                payment.status = Payment.Status.PAID
                payment_updates.append('status')

            if payment_updates:
                payment.save(update_fields=payment_updates)

            order = payment.order
            order_updates: list[str] = []
            if order.payment_status != Order.PaymentStatus.PAID:
                order.payment_status = Order.PaymentStatus.PAID
                order_updates.append('payment_status')
            if order.status == Order.Status.PENDING:
                order.status = Order.Status.CONFIRMED
                order_updates.append('status')

            if order_updates:
                order.save(update_fields=order_updates)

            CommissionRecord.objects.filter(
                order_item__order=order,
                status=CommissionRecord.Status.PENDING,
            ).update(status=CommissionRecord.Status.CLEARED)

    @staticmethod
    def _handle_payment_failed(intent: dict) -> None:
        intent_id = PaymentViewSet._stripe_value(intent, 'id')
        metadata = PaymentViewSet._stripe_value(intent, 'metadata', {}) or {}
        order_id = PaymentViewSet._stripe_value(metadata, 'order_id')

        payment = Payment.objects.select_related('order').filter(payment_intent_id=intent_id).first()
        if payment is None and order_id:
            payment = Payment.objects.select_related('order').filter(order_id=order_id).first()

        if payment is None:
            return

        update_fields = ['status']
        if payment.payment_intent_id != intent_id:
            payment.payment_intent_id = intent_id
            update_fields.append('payment_intent_id')

        payment.status = Payment.Status.FAILED
        payment.save(update_fields=update_fields)

class StripeWebhookView(View):
    def post(self, request):
        payload = request.body
        sig_header = request.META.get('HTTP_STRIPE_SIGNATURE', '')

        try:
            event = stripe.Webhook.construct_event(
                payload, sig_header, settings.STRIPE_WEBHOOK_SECRET
            )
        except (ValueError, stripe.error.SignatureVerificationError):
            return HttpResponse(status=400)

        if event['type'] == 'payment_intent.succeeded':
            PaymentViewSet._handle_payment_succeeded(event['data']['object'])
        elif event['type'] == 'payment_intent.payment_failed':
            PaymentViewSet._handle_payment_failed(event['data']['object'])

        return HttpResponse(status=200)

class CommissionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = CommissionSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        role = getattr(user, 'role', None)

        qs = CommissionRecord.objects.select_related('vendor', 'order_item')

        if role == 'admin':
            return qs.all()

        try:
            return qs.filter(vendor=user.vendor_profile)
        except VendorProfile.DoesNotExist:
            return qs.none()


class PayoutViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PayoutSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        role = getattr(user, 'role', None)

        qs = (
            PayoutRequest.objects
            .select_related('vendor')
            .prefetch_related('items__commission')
        )

        if role == 'admin':
            return qs.all()

        try:
            return qs.filter(vendor=user.vendor_profile)
        except VendorProfile.DoesNotExist:
            return qs.none()