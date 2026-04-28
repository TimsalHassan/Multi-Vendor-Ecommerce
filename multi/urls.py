"""
URL configuration for multi project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import  static
from django.views.decorators.csrf import csrf_exempt

from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework import routers
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView, SpectacularRedocView
from accounts.views import (UserViewSet, AddressViewSet, VendorProfileViewSet, CustomerProfileViewSet, VerifyEmailView)
from products.views import (CategoryViewSet, ProductViewSet, ReviewViewSet, ProductVariantViewSet, ProductImageViewSet)
from orders.views import (CartViewSet, CartItemViewSet, OrderViewSet, OrderItemViewSet,
    ShipmentViewSet, PaymentViewSet, CommissionViewSet, PayoutViewSet, StripeWebhookView)

routers = routers.DefaultRouter()

routers.register(r'users', UserViewSet, basename='user')
routers.register(r'addresses', AddressViewSet, basename='address')
routers.register(r'vendor-profile', VendorProfileViewSet, basename='vendor-profile')
routers.register(r'customer-profile', CustomerProfileViewSet, basename='customer-profile')
routers.register(r'products', ProductViewSet, basename='product')
routers.register(r'categories', CategoryViewSet, basename='category')
routers.register(r'product-images', ProductImageViewSet, basename='product-image')
routers.register(r'product-variants', ProductVariantViewSet, basename='product-variant')
routers.register(r'reviews', ReviewViewSet, basename='review')
routers.register(r'orders', OrderViewSet, basename='order')
routers.register(r'order-items', OrderItemViewSet, basename='order-item')
routers.register(r'carts', CartViewSet, basename='cart')
routers.register(r'cart-items', CartItemViewSet, basename='cart-item')
routers.register(r'shipments', ShipmentViewSet, basename='shipment')
routers.register(r'payments', PaymentViewSet, basename='payment')
routers.register(r'commissions', CommissionViewSet, basename='commission')
routers.register(r'payouts', PayoutViewSet, basename='payout')



urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/payments/stripe-webhook/', csrf_exempt(StripeWebhookView.as_view()), name='stripe-webhook'),
    path(
        'api/orders/payments/create-intent/',
        PaymentViewSet.as_view({'post': 'create_payment_intent'}), name='order-payment-create-intent'),
    path('api/', include(routers.urls)),
    path('api/verify-email/', VerifyEmailView.as_view(), name='verify-email'),
    path('api/token/',         TokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/token/refresh/', TokenRefreshView.as_view(),   name='token_refresh'),
    path('', include('rest_framework.urls')),
    path('api/schema/', SpectacularAPIView.as_view(),                      name='schema'),
    path('api/docs/',   SpectacularSwaggerView.as_view(url_name='schema'), name='swagger-ui'),
    path('api/redoc/',  SpectacularRedocView.as_view(url_name='schema'),   name='redoc'),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
