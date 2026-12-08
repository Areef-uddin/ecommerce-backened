from django.urls import path, include
from rest_framework.routers import DefaultRouter
from rest_framework_simplejwt.views import TokenRefreshView
from .views import (
    register_view,
    login_view,
    google_auth_view,
    admin_login_view,
    admin_customers_view,
    admin_customer_wallet_view,
    wallet_view,
    wallet_topup_view,
    send_otp_view,
    verify_otp_view,
    profile_view,
    AddressViewSet
)

router = DefaultRouter()
router.register('addresses', AddressViewSet, basename='address')

urlpatterns = [
    path('register/', register_view, name='register'),
    path('login/', login_view, name='login'),
    path('google/', google_auth_view, name='google_auth'),
    path('admin-login/', admin_login_view, name='admin_login'),
    path('admin/customers/', admin_customers_view, name='admin_customers'),
    path('admin/customers/<int:pk>/wallet/', admin_customer_wallet_view, name='admin_customer_wallet'),
    path('wallet/', wallet_view, name='wallet'),
    path('wallet/topup/', wallet_topup_view, name='wallet_topup'),
    path('token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('otp/send/', send_otp_view, name='send_otp'),
    path('otp/verify/', verify_otp_view, name='verify_otp'),
    path('profile/', profile_view, name='profile'),
    path('', include(router.urls)),
]
