from rest_framework import serializers
from django.contrib.auth.password_validation import validate_password
from .models import User, UserAddress, VendorProfile, CustomerProfile


class AddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = UserAddress
        fields = [
            'id', 'street_address',
            'city', 'state', 'postal_code', 'country', 'is_default'
        ]

    def create(self, validated_data):
        # Support both serializer.save(user=...) and context-based user assignment.
        user = validated_data.pop('user', self.context['request'].user)
        return UserAddress.objects.create(user=user, **validated_data)


class VendorProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = VendorProfile
        fields = [
            'id', 'company_name', 'company_slug', 'company_description',
            'logo_url', 'banner_url', 'commission_rate',
            'payout_threshold', 'is_approved'
        ]
        read_only_fields = ['commission_rate', 'payout_threshold', 'is_approved']


class CustomerProfileSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerProfile
        fields = ['id', 'phone_number']


class UserSerializer(serializers.ModelSerializer):
    vendor_profile = VendorProfileSerializer(read_only=True)
    customer_profile = CustomerProfileSerializer(read_only=True)
    addresses = AddressSerializer(many=True, read_only=True)

    class Meta:
        model = User
        fields = [
            'id', 'username', 'email', 'role',
            'is_active', 'date_joined',
            'vendor_profile', 'customer_profile', 'addresses'
        ]

class UserRegistrationSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, validators=[validate_password])
    password_confirm = serializers.CharField(write_only=True)

    class Meta:
        model = User
        fields = ['username', 'email', 'password', 'password_confirm']

    def validate(self, attrs):
        if attrs['password'] != attrs.pop('password_confirm'):
            raise serializers.ValidationError({'password_confirm': 'Passwords do not match.'})
        return attrs

    def create(self, validated_data):
        return User.objects.create_user(
            username=validated_data['username'],
            email=validated_data['email'],
            password=validated_data['password'],
            role=User.Role.CUSTOMER, 
        )

class VendorRegistrationSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, validators=[validate_password])
    password_confirm = serializers.CharField(write_only=True)
    shop_name = serializers.CharField()
    description = serializers.CharField(required=False, allow_blank=True)
    logo = serializers.ImageField(required=False)
    banner = serializers.ImageField(required=False)

    class Meta:
        model = User
        fields = [
            'username', 'email', 'password', 'password_confirm',
            'shop_name', 'description',
            'logo', 'banner'
        ]

    def validate(self, attrs):
        if attrs['password'] != attrs.pop('password_confirm'):
            raise serializers.ValidationError({'password_confirm': 'Passwords do not match.'})
        return attrs

    def create(self, validated_data):
        from django.db import transaction
        vendor_fields = {
            'shop_name': validated_data.pop('shop_name'),
            'description': validated_data.pop('description', ''),
            'logo': validated_data.pop('logo', ''),
            'banner': validated_data.pop('banner', ''),
        }
        with transaction.atomic():
            user = User.objects.create_user(
                username=validated_data['username'],
                email=validated_data['email'],
                password=validated_data['password'],
                role=User.Role.VENDOR,
            )
            VendorProfile.objects.create(user=user, **vendor_fields)
        return user


class UserLoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)


class PasswordChangeSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, validators=[validate_password])
    new_password_confirm = serializers.CharField(write_only=True)

    def validate_old_password(self, value):
        user = self.context['request'].user
        if not user.check_password(value):
            raise serializers.ValidationError('Current password is incorrect.')
        return value

    def validate(self, attrs):
        if attrs['new_password'] != attrs['new_password_confirm']:
            raise serializers.ValidationError({'new_password_confirm': 'Passwords do not match.'})
        return attrs

    def save(self):
        user = self.context['request'].user
        user.set_password(self.validated_data['new_password'])
        user.save()


class VendorProfileUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = VendorProfile
        fields = ['name', 'slug', 'description', 'logo', 'banner']


class CustomerProfileUpdateSerializer(serializers.ModelSerializer):
    class Meta:
        model = CustomerProfile
        fields = ['phone_number']