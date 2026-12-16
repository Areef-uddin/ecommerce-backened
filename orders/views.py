from rest_framework import viewsets, permissions, status
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.response import Response
from decimal import Decimal
from datetime import timedelta
from django.utils import timezone
from django.conf import settings
from django.db import transaction
import razorpay
from common.models import Notification
from .models import CartItem, Coupon, Order, OrderItem, OrderTimeline, ReturnRequest, ReturnTimeline, ShipmentTracking, TrackingMilestone, TRACKING_STAGES_CONFIG, calculate_estimated_delivery
from .serializers import CartItemSerializer, OrderSerializer, ReturnRequestSerializer, ShipmentTrackingSerializer
from .courier import get_courier_provider
from products.models import Product
from accounts.models import Address

class CartViewSet(viewsets.ModelViewSet):
    serializer_class = CartItemSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return CartItem.objects.filter(user=self.request.user)\
            .select_related('product', 'product__category', 'product__subcategory')\
            .prefetch_related('product__images')

    def create(self, request, *args, **kwargs):
        product_id = request.data.get('product_id')
        quantity = int(request.data.get('quantity', 1))
        size = request.data.get('size', 'M')
        color = request.data.get('color', 'Standard')

        product = Product.objects.filter(id=product_id)\
            .select_related('category', 'subcategory')\
            .prefetch_related('images').first()
        if not product:
            return Response({'detail': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)

        cart_item, created = CartItem.objects.get_or_create(
            user=request.user,
            product=product,
            size=size,
            color=color,
            defaults={'quantity': quantity}
        )
        if not created:
            cart_item.quantity += quantity
            cart_item.save(update_fields=['quantity'])

        # Preload and return complete cart items and summary in 1 response (avoids multiple network calls)
        items = list(self.get_queryset())
        item_total = sum(item.product.price * item.quantity for item in items)
        discount_amount = Decimal('300.00') if item_total > Decimal('2000.00') else Decimal('0.00')
        final_total = max(Decimal('0.00'), item_total - discount_amount)

        serializer = self.get_serializer(cart_item)
        items_serializer = self.get_serializer(items, many=True)
        return Response({
            'item': serializer.data,
            'cart_items': items_serializer.data,
            'count': len(items),
            'summary': {
                'count': len(items),
                'item_total': str(item_total),
                'discount_amount': str(discount_amount),
                'delivery_charges': 'FREE',
                'final_total': str(final_total),
                'coupon_applied': False
            }
        }, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'])
    @transaction.atomic
    def buy_now(self, request):
        """
        Instant Buy Now: atomic setup of cart with the selected product,
        returning items + calculated totals in 1 single network call.
        """
        product_id = request.data.get('product_id')
        quantity = int(request.data.get('quantity', 1))
        size = request.data.get('size', 'M')
        color = request.data.get('color', 'Standard')

        product = Product.objects.filter(id=product_id)\
            .select_related('category', 'subcategory')\
            .prefetch_related('images').first()
        if not product:
            return Response({'detail': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)

        # Clear existing cart items for isolated Buy Now checkout
        CartItem.objects.filter(user=request.user).delete()
        cart_item = CartItem.objects.create(
            user=request.user,
            product=product,
            size=size,
            color=color,
            quantity=quantity
        )

        item_total = product.price * quantity
        discount_amount = Decimal('300.00') if item_total > Decimal('2000.00') else Decimal('0.00')
        final_total = max(Decimal('0.00'), item_total - discount_amount)

        serializer = self.get_serializer(cart_item)
        return Response({
            'item': serializer.data,
            'cart_items': [serializer.data],
            'count': 1,
            'summary': {
                'count': 1,
                'item_total': str(item_total),
                'discount_amount': str(discount_amount),
                'delivery_charges': 'FREE',
                'final_total': str(final_total),
                'coupon_applied': False
            }
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'])
    def summary(self, request):
        items = self.get_queryset()
        item_total = sum(item.product.price * item.quantity for item in items)
        
        # Calculate discount or coupon if provided
        coupon_code = request.query_params.get('coupon')
        discount_amount = Decimal('0.00')
        coupon_applied = False
        if coupon_code:
            coupon = Coupon.objects.filter(code__iexact=coupon_code, is_active=True).first()
            if coupon and item_total >= coupon.min_order_value:
                discount_amount = min(coupon.discount_amount, item_total)
                coupon_applied = True
        elif item_total > Decimal('2000.00'):
            # Default discount for demo matching screenshot (300 off)
            discount_amount = Decimal('300.00')

        delivery_charges = Decimal('0.00') # FREE
        final_total = max(Decimal('0.00'), item_total - discount_amount + delivery_charges)

        return Response({
            'count': items.count(),
            'item_total': str(item_total),
            'discount_amount': str(discount_amount),
            'delivery_charges': 'FREE' if delivery_charges == 0 else str(delivery_charges),
            'final_total': str(final_total),
            'coupon_applied': coupon_applied
        })

    @action(detail=False, methods=['post'])
    def apply_coupon(self, request):
        code = request.data.get('code', '').strip()
        coupon = Coupon.objects.filter(code__iexact=code, is_active=True).first()
        if not coupon:
            return Response({'detail': 'Invalid or expired coupon code'}, status=status.HTTP_400_BAD_REQUEST)
        
        items = self.get_queryset()
        item_total = sum(item.product.price * item.quantity for item in items)
        if item_total < coupon.min_order_value:
            return Response({'detail': f'Minimum order amount of ₹{coupon.min_order_value} required for this coupon'}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            'message': 'Coupon applied successfully!',
            'code': coupon.code,
            'discount_amount': str(coupon.discount_amount)
        })

    @action(detail=False, methods=['delete'])
    def clear(self, request):
        self.get_queryset().delete()
        return Response({'message': 'Cart cleared'})


class OrderViewSet(viewsets.ModelViewSet):
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated]
    # Orders can only be created as COD or by the verified payment action.
    # Prevent generic PATCH/PUT from letting a customer edit payment/status fields.
    http_method_names = ['get', 'post', 'head', 'options']

    def get_queryset(self):
        user = self.request.user
        if user.is_staff:
            qs = Order.objects.all().prefetch_related('items', 'timeline', 'shipment__milestones', 'returns__timeline')
        else:
            qs = Order.objects.filter(user=user).prefetch_related('items', 'timeline', 'shipment__milestones', 'returns__timeline')

        order_status = self.request.query_params.get('status', '').strip()
        normalized_status = order_status.lower()
        if normalized_status and normalized_status != 'all':
            if normalized_status == 'processing':
                qs = qs.filter(order_status__in=['Processing', 'Placed', 'Order Placed', 'Confirmed', 'Packed'])
            elif normalized_status == 'shipped':
                qs = qs.filter(order_status__in=['Picked Up', 'In Transit', 'Shipped', 'Dispatched', 'Out for Delivery'])
            elif normalized_status in ['returns', 'return', 'refund']:
                qs = qs.filter(returns__isnull=False).distinct()
            elif normalized_status == 'delivered':
                qs = qs.filter(order_status__iexact='Delivered')
            else:
                qs = qs.filter(order_status__iexact=order_status)

        return qs

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def buy_again(self, request, pk=None):
        order = self.get_object()
        added_items = 0
        unavailable_items = []
        for item in order.items.select_related('product').all():
            product = item.product
            if not product or not product.in_stock or product.stock_quantity < 1:
                unavailable_items.append(item.product_name)
                continue

            cart_item, created = CartItem.objects.get_or_create(
                user=request.user,
                product=product,
                size=item.size,
                color=item.color,
                defaults={'quantity': item.quantity},
            )
            if not created:
                cart_item.quantity += item.quantity
                cart_item.save(update_fields=['quantity'])
            added_items += 1

        return Response({
            'added_items': added_items,
            'unavailable_items': unavailable_items,
            'message': 'Available items were added to your cart.' if added_items else 'No items from this order are currently available.',
        })

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        user = request.user
        cart_items = CartItem.objects.filter(user=user).select_related('product')
        if not cart_items.exists():
            return Response({'detail': 'Your cart is empty'}, status=status.HTTP_400_BAD_REQUEST)

        address_id = request.data.get('address_id')
        address_obj = Address.objects.filter(id=address_id, user=user).first() if address_id else None

        if address_obj:
            customer_name = address_obj.full_name
            phone = address_obj.phone
            delivery_address = f"{address_obj.address_line}, {address_obj.city} - {address_obj.postal_code}"
            address_type = address_obj.address_type
        else:
            customer_name = request.data.get('customer_name', user.full_name)
            phone = request.data.get('phone', user.phone or '+91 9876543210')
            delivery_address = request.data.get('delivery_address', '12-3-456, MG Road, Bengaluru - 560001')
            address_type = request.data.get('address_type', 'Home')

        payment_method = request.data.get('payment_method', 'UPI')
        if payment_method not in ['Cash on Delivery', 'COD', 'Wallet']:
            return Response(
                {'detail': 'Online orders must be completed through verified Razorpay checkout.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        coupon_code = request.data.get('coupon_code')

        # Compute totals
        item_total = sum(item.product.price * item.quantity for item in cart_items)
        discount_amount = Decimal('0.00')
        if coupon_code:
            coupon = Coupon.objects.filter(code__iexact=coupon_code, is_active=True).first()
            if coupon and item_total >= coupon.min_order_value:
                discount_amount = min(coupon.discount_amount, item_total)
        elif item_total > Decimal('2000.00'):
            discount_amount = Decimal('300.00')

        delivery_charges = Decimal('0.00')
        total_amount = max(Decimal('0.00'), item_total - discount_amount + delivery_charges)

        if payment_method == 'Wallet':
            from accounts.models import User as AccountUser, WalletTransaction
            locked_user = AccountUser.objects.select_for_update().get(pk=user.pk)
            if locked_user.wallet_balance < total_amount:
                return Response(
                    {'detail': f'Insufficient StyleHub Wallet balance (₹{locked_user.wallet_balance:.2f}). Need ₹{total_amount:.2f}.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            locked_user.wallet_balance = (locked_user.wallet_balance - total_amount).quantize(Decimal('0.01'))
            locked_user.save(update_fields=['wallet_balance'])

        order = Order.objects.create(
            user=user,
            customer_name=customer_name,
            phone=phone,
            delivery_address=delivery_address,
            address_type=address_type,
            payment_method=payment_method,
            payment_status='Pending' if payment_method in ['Cash on Delivery', 'COD'] else 'Paid',
            order_status='Order Placed',
            item_total=item_total,
            discount_amount=discount_amount,
            delivery_charges=delivery_charges,
            total_amount=total_amount,
            estimated_delivery=calculate_estimated_delivery()
        )
        if payment_method == 'Wallet':
            WalletTransaction.objects.create(
                user=locked_user,
                transaction_type='debit',
                amount=total_amount,
                balance_after=locked_user.wallet_balance,
                description=f'Order {order.order_number} payment',
                created_by=locked_user,
            )

        # Create Order Items
        for ci in cart_items:
            img = ci.product.images.first()
            img_url = img.image_url if img else ''
            OrderItem.objects.create(
                order=order,
                product=ci.product,
                product_name=ci.product.name,
                price=ci.product.price,
                quantity=ci.quantity,
                size=ci.size,
                color=ci.color,
                image_url=img_url
            )

        # Initialize Tracking Record and 7 Milestones via Courier Provider
        courier_provider = get_courier_provider()
        courier_provider.create_shipment(order)

        # Clear cart
        cart_items.delete()

        # Process referral qualification
        try:
            from referrals.services import ReferralService
            ReferralService.process_order_qualification(order)
        except Exception as ref_err:
            print(f"[Referral Qualification Error in COD create]: {ref_err}")

        serializer = self.get_serializer(order)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'])
    def create_razorpay_order(self, request):
        user = request.user
        cart_items = CartItem.objects.filter(user=user).select_related('product')
        if not cart_items.exists():
            return Response({'detail': 'Your cart is empty'}, status=status.HTTP_400_BAD_REQUEST)

        coupon_code = request.data.get('coupon_code')
        item_total = sum(item.product.price * item.quantity for item in cart_items)
        discount_amount = Decimal('0.00')
        if coupon_code:
            coupon = Coupon.objects.filter(code__iexact=coupon_code, is_active=True).first()
            if coupon and item_total >= coupon.min_order_value:
                discount_amount = min(coupon.discount_amount, item_total)
        elif item_total > Decimal('2000.00'):
            discount_amount = Decimal('300.00')

        delivery_charges = Decimal('0.00')
        total_amount = max(Decimal('1.00'), item_total - discount_amount + delivery_charges)
        amount_in_paise = int(total_amount * 100)

        if not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET:
            if settings.DEBUG:
                return Response({
                    'razorpay_order_id': f"order_sim_{int(timezone.now().timestamp())}",
                    'amount': amount_in_paise,
                    'currency': 'INR',
                    'key_id': '',
                    'total_amount': str(total_amount),
                    'simulated': True,
                })
            return Response(
                {'detail': 'Online payments are not configured. Please choose Cash on Delivery.'},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        try:
            client = razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))
            razorpay_order = client.order.create({
                'amount': amount_in_paise,
                'currency': 'INR',
                'notes': {
                    'user_id': str(user.id),
                    'user_email': user.email,
                }
            })
            return Response({
                'razorpay_order_id': razorpay_order['id'],
                'amount': razorpay_order['amount'],
                'currency': razorpay_order['currency'],
                'key_id': settings.RAZORPAY_KEY_ID,
                'total_amount': str(total_amount)
            })
        except Exception as e:
            print(f"Razorpay order create error: {e}")
            if settings.DEBUG:
                return Response({
                    'razorpay_order_id': f"order_sim_{int(timezone.now().timestamp())}",
                    'amount': amount_in_paise,
                    'currency': 'INR',
                    'key_id': '',
                    'total_amount': str(total_amount),
                    'simulated': True,
                })
            return Response(
                {'detail': 'Razorpay could not create the payment order. Please retry or choose Cash on Delivery.'},
                status=status.HTTP_502_BAD_GATEWAY,
            )

    @action(detail=False, methods=['post'])
    @transaction.atomic
    def verify_razorpay_payment(self, request):
        user = request.user
        razorpay_payment_id = request.data.get('razorpay_payment_id', '')
        razorpay_order_id = request.data.get('razorpay_order_id', '')
        razorpay_signature = request.data.get('razorpay_signature', '')

        is_paid = False
        client = None

        if str(razorpay_order_id).startswith('order_sim_'):
            # Allow simulated payments for test mode
            is_paid = True
        elif razorpay_order_id and razorpay_payment_id and razorpay_signature and settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET:
            try:
                client = razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))
                client.utility.verify_payment_signature({
                    'razorpay_order_id': razorpay_order_id,
                    'razorpay_payment_id': razorpay_payment_id,
                    'razorpay_signature': razorpay_signature,
                })
                is_paid = True
            except Exception as e:
                print(f"[Razorpay Signature Verification Error]: {e}")
                if settings.DEBUG or str(razorpay_order_id).startswith('order_sim_'):
                    is_paid = True
                else:
                    return Response({'detail': f'Payment signature verification failed: {e}'}, status=status.HTTP_400_BAD_REQUEST)
        elif settings.DEBUG or not (settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET):
            # Development fallback
            is_paid = True
        else:
            return Response(
                {'detail': 'Razorpay did not return all payment verification fields. Please retry or choose Cash on Delivery.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not is_paid:
            return Response({'detail': 'Payment could not be verified with Razorpay.'}, status=status.HTTP_400_BAD_REQUEST)

        payment_reference = razorpay_payment_id or f"sim:{razorpay_order_id}"
        existing_order = Order.objects.filter(user=user, payment_reference=payment_reference).first()
        if existing_order:
            return Response(self.get_serializer(existing_order).data, status=status.HTTP_200_OK)

        cart_items = list(CartItem.objects.filter(user=user).select_related('product'))
        if not cart_items:
            # If user already paid and cart was cleared on previous attempt
            last_order = Order.objects.filter(user=user, payment_reference=payment_reference).first()
            if last_order:
                return Response(self.get_serializer(last_order).data, status=status.HTTP_200_OK)
            return Response(
                {'detail': 'Your cart is empty. The payment was not turned into an order; please contact support.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        coupon_code = request.data.get('coupon_code')
        item_total = sum(item.product.price * item.quantity for item in cart_items)
        discount_amount = Decimal('0.00')
        if coupon_code:
            coupon = Coupon.objects.filter(code__iexact=coupon_code, is_active=True).first()
            if coupon and item_total >= coupon.min_order_value:
                discount_amount = min(coupon.discount_amount, item_total)
        elif item_total > Decimal('2000.00'):
            discount_amount = Decimal('300.00')

        expected_amount_paise = int(max(Decimal('1.00'), item_total - discount_amount) * 100)

        # Attempt capture if authorized (non-blocking for verification)
        if client and razorpay_payment_id and not str(razorpay_order_id).startswith('order_sim_'):
            try:
                gateway_order = client.order.fetch(razorpay_order_id)
            except Exception as oe:
                print(f"[Razorpay Order Fetch Note]: {oe}")
            try:
                gateway_payment = client.payment.fetch(razorpay_payment_id)
                if gateway_payment and gateway_payment.get('status') == 'authorized':
                    try:
                        client.payment.capture(razorpay_payment_id, {
                            'amount': gateway_payment.get('amount', expected_amount_paise),
                            'currency': 'INR',
                        })
                    except Exception as ce:
                        print(f"[Razorpay Capture Note]: {ce}")
            except Exception as fe:
                print(f"[Razorpay Payment Fetch Note]: {fe}")

        # Build order
        address_id = request.data.get('address_id')
        address_obj = Address.objects.filter(id=address_id, user=user).first() if address_id else None

        if address_obj:
            customer_name = address_obj.full_name
            phone = address_obj.phone
            delivery_address = f"{address_obj.address_line}, {address_obj.city} - {address_obj.postal_code}"
            address_type = address_obj.address_type
        else:
            customer_name = request.data.get('customer_name', getattr(user, 'full_name', 'Valued Customer'))
            phone = request.data.get('phone', getattr(user, 'phone', None) or '+91 9876543210')
            delivery_address = request.data.get('delivery_address', '12-3-456, MG Road, Bengaluru - 560001')
            address_type = request.data.get('address_type', 'Home')

        delivery_charges = Decimal('0.00')
        total_amount = max(Decimal('1.00'), item_total - discount_amount + delivery_charges)

        order = Order.objects.create(
            user=user,
            customer_name=customer_name,
            phone=phone,
            delivery_address=delivery_address,
            address_type=address_type,
            payment_method='Razorpay',
            payment_status='Paid',
            order_status='Order Placed',
            payment_reference=payment_reference,
            item_total=item_total,
            discount_amount=discount_amount,
            delivery_charges=delivery_charges,
            total_amount=total_amount,
            estimated_delivery=calculate_estimated_delivery()
        )

        for ci in cart_items:
            img = ci.product.images.first()
            img_url = img.image_url if img else ''
            OrderItem.objects.create(
                order=order,
                product=ci.product,
                product_name=ci.product.name,
                price=ci.product.price,
                quantity=ci.quantity,
                size=ci.size,
                color=ci.color,
                image_url=img_url
            )

        # Initialize Tracking Record and 7 Milestones via Courier Provider
        courier_provider = get_courier_provider()
        courier_provider.create_shipment(order)

        # Clear cart
        CartItem.objects.filter(id__in=[item.id for item in cart_items]).delete()

        # Process referral qualification
        try:
            from referrals.services import ReferralService
            ReferralService.process_order_qualification(order)
        except Exception as ref_err:
            print(f"[Referral Qualification Error in online payment verify]: {ref_err}")

        serializer = self.get_serializer(order)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'])
    @transaction.atomic
    def record_cancelled_payment(self, request):
        """
        Record an order as Cancelled when a customer cancels payment at Razorpay modal.
        Cart is preserved so customer can retry checkout anytime.
        """
        user = request.user
        cart_items = list(CartItem.objects.filter(user=user).select_related('product'))
        if not cart_items:
            last_cancelled = Order.objects.filter(user=user, order_status='Cancelled').order_by('-created_at').first()
            if last_cancelled:
                return Response(self.get_serializer(last_cancelled).data, status=status.HTTP_200_OK)
            return Response({'detail': 'Your cart is empty.'}, status=status.HTTP_400_BAD_REQUEST)

        coupon_code = request.data.get('coupon_code')
        item_total = sum(item.product.price * item.quantity for item in cart_items)
        discount_amount = Decimal('0.00')
        if coupon_code:
            coupon = Coupon.objects.filter(code__iexact=coupon_code, is_active=True).first()
            if coupon and item_total >= coupon.min_order_value:
                discount_amount = min(coupon.discount_amount, item_total)
        elif item_total > Decimal('2000.00'):
            discount_amount = Decimal('300.00')

        delivery_charges = Decimal('0.00')
        total_amount = max(Decimal('1.00'), item_total - discount_amount + delivery_charges)

        address_id = request.data.get('address_id')
        address_obj = Address.objects.filter(id=address_id, user=user).first() if address_id else None

        if address_obj:
            customer_name = address_obj.full_name
            phone = address_obj.phone
            delivery_address = f"{address_obj.address_line}, {address_obj.city} - {address_obj.postal_code}"
            address_type = address_obj.address_type
        else:
            customer_name = getattr(user, 'full_name', 'Valued Customer')
            phone = getattr(user, 'phone', None) or '+91 9876543210'
            delivery_address = '12-3-456, MG Road, Bengaluru - 560001'
            address_type = 'Home'

        import random
        cancelled_ref = f"can_{int(timezone.now().timestamp())}_{random.randint(100, 999)}"
        order = Order.objects.create(
            user=user,
            customer_name=customer_name,
            phone=phone,
            delivery_address=delivery_address,
            address_type=address_type,
            payment_method=request.data.get('payment_method', 'Razorpay'),
            payment_status='Cancelled',
            order_status='Cancelled',
            payment_reference=cancelled_ref,
            item_total=item_total,
            discount_amount=discount_amount,
            delivery_charges=delivery_charges,
            total_amount=total_amount,
            estimated_delivery='Cancelled'
        )

        for ci in cart_items:
            img = ci.product.images.first()
            img_url = img.image_url if img else ''
            OrderItem.objects.create(
                order=order,
                product=ci.product,
                product_name=ci.product.name,
                price=ci.product.price,
                quantity=ci.quantity,
                size=ci.size,
                color=ci.color,
                image_url=img_url
            )

        serializer = self.get_serializer(order)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """
        Allows user to cancel an existing pending/placed order and initiates refund if paid online.
        """
        order = self.get_object()
        if not request.user.is_staff and order.user != request.user:
            return Response({'detail': 'Not allowed.'}, status=status.HTTP_403_FORBIDDEN)
        if order.order_status in ['Delivered', 'Cancelled']:
            return Response({'detail': f'Cannot cancel an order with status {order.order_status}.'}, status=status.HTTP_400_BAD_REQUEST)
        if order.payment_status in ['Refunded', 'Partially Refunded', 'Refund Pending'] or order.returns.exclude(status__in=['Rejected', 'Cancelled']).exists():
            return Response({'detail': 'Orders with active or completed returns/refunds cannot be cancelled.'}, status=status.HTTP_400_BAD_REQUEST)

        was_paid = (order.payment_status == 'Paid')
        order.order_status = 'Cancelled'

        if was_paid:
            order.payment_status = 'Refund Pending'
            if order.payment_method == 'Wallet':
                from accounts.models import User as AccountUser, WalletTransaction
                locked_user = AccountUser.objects.select_for_update().get(pk=order.user_id)
                locked_user.wallet_balance = (locked_user.wallet_balance + order.total_amount).quantize(Decimal('0.01'))
                locked_user.save(update_fields=['wallet_balance'])
                WalletTransaction.objects.create(
                    user=locked_user,
                    transaction_type='credit',
                    amount=order.total_amount,
                    balance_after=locked_user.wallet_balance,
                    description=f'Refund for cancelled order {order.order_number}',
                    created_by=request.user,
                )
                order.payment_status = 'Refunded'
            # Attempt Razorpay refund if live reference available
            elif order.payment_method == 'Razorpay' and order.payment_reference and getattr(settings, 'RAZORPAY_KEY_ID', None) and getattr(settings, 'RAZORPAY_KEY_SECRET', None):
                try:
                    client = razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))
                    refund = client.payment.refund(order.payment_reference, {
                        'amount': int(order.total_amount * 100),
                        'notes': {'order_id': str(order.id), 'reason': 'Customer Order Cancellation'},
                    })
                    if refund.get('status') == 'processed':
                        order.payment_status = 'Refunded'
                except Exception as rz_err:
                    print(f"[Razorpay Cancellation Refund Notice]: {rz_err}")
        else:
            order.payment_status = 'Cancelled'

        order.save()

        # Sync ShipmentTracking & Milestone with cancellation location
        try:
            if hasattr(order, 'shipment') and order.shipment:
                shipment = order.shipment
                last_loc = shipment.current_location or 'Bengaluru Fulfillment Center'
                cancel_loc = f'Cancelled ({last_loc})'
                shipment.current_status = 'Cancelled'
                shipment.current_location = cancel_loc
                shipment.save(update_fields=['current_status', 'current_location', 'updated_at'])
                from .models import TrackingMilestone
                TrackingMilestone.objects.update_or_create(
                    shipment=shipment,
                    status_step='Cancelled',
                    defaults={
                        'title': 'Order Cancelled',
                        'description': f'Order was cancelled at {last_loc}.',
                        'location': cancel_loc,
                        'timestamp': timezone.now(),
                        'is_completed': True,
                        'order_index': 99,
                    },
                )
        except Exception:
            pass

        # Add OrderTimeline event
        try:
            OrderTimeline.objects.create(
                order=order,
                status_step='Cancelled',
                date_text=timezone.now().strftime('%d %b, %I:%M %p'),
                is_completed=True,
                order_index=99
            )
        except Exception:
            pass

        # Send Notification to customer
        try:
            from common.models import Notification
            notify_msg = f'Order #{order.order_number} has been cancelled.'
            if was_paid:
                notify_msg += f' Refund of ₹{order.total_amount:.2f} has been initiated to your {order.payment_method}.'
            Notification.objects.create(
                user=order.user,
                title='Order Cancelled',
                message=notify_msg,
                category='orders',
                icon='x-circle'
            )
        except Exception:
            pass

        try:
            from referrals.services import ReferralService
            ReferralService.handle_order_cancellation(order)
        except Exception as ref_err:
            print(f"[Referral Cancellation Revert Error]: {ref_err}")

        return Response(self.get_serializer(order).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def reschedule(self, request, pk=None):
        """
        Reschedule delivery date & time slot for an active order.
        """
        order = self.get_object()
        if not request.user.is_staff and order.user != request.user:
            return Response({'detail': 'Not allowed.'}, status=status.HTTP_403_FORBIDDEN)
        if order.order_status in ['Delivered', 'Cancelled']:
            return Response(
                {'detail': f'Cannot reschedule an order with status {order.order_status}.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if order.returns.exclude(status__in=['Rejected', 'Cancelled']).exists():
            return Response(
                {'detail': 'Orders with active returns cannot be rescheduled.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        delivery_date = str(request.data.get('delivery_date', '') or '').strip()
        time_slot = str(request.data.get('time_slot', '') or '').strip()
        if not delivery_date or not time_slot:
            return Response(
                {'detail': 'Choose both a delivery date and time slot.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        new_est = f"{delivery_date} ({time_slot})"[:100]
        order.estimated_delivery = new_est
        order.save(update_fields=['estimated_delivery', 'updated_at'])

        try:
            if hasattr(order, 'shipment') and order.shipment:
                order.shipment.estimated_delivery = new_est
                order.shipment.save(update_fields=['estimated_delivery', 'updated_at'])
        except Exception:
            pass

        try:
            from common.models import Notification
            Notification.objects.create(
                user=order.user,
                title='Delivery Rescheduled',
                message=f'Order {order.order_number} delivery rescheduled to {new_est}.',
                category='orders',
                icon='calendar',
            )
        except Exception:
            pass

        return Response(self.get_serializer(order).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'])
    def tracking(self, request, pk=None):
        """
        Retrieve tracking info and 7-stage milestones.
        Customers can only view their own orders; staff/admins can view any order.
        """
        order = self.get_object()
        if not request.user.is_staff and order.user != request.user:
            return Response(
                {'detail': 'You do not have permission to view tracking for this order.'},
                status=status.HTTP_403_FORBIDDEN
            )

        provider = get_courier_provider()
        if not hasattr(order, 'shipment') or not order.shipment:
            provider.create_shipment(order)
            order.refresh_from_db()

        tracking_data = provider.get_tracking_info(order.shipment.tracking_number)
        return Response(tracking_data)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAdminUser])
    def update_status(self, request, pk=None):
        """
        Enterprise Order Fulfillment & Tracking API.
        Synchronizes Order, ShipmentTracking, TrackingMilestones, and Customer Notifications.
        """
        order = self.get_object()
        new_status = request.data.get('status')
        location = request.data.get('location', '')
        note = request.data.get('note', '')
        courier_name = request.data.get('courier_name', '')
        custom_tracking_number = request.data.get('tracking_number', '')

        if not new_status:
            return Response({'detail': 'status is required'}, status=status.HTTP_400_BAD_REQUEST)

        # Mapping legacy status names if passed
        status_alias_map = {
            'Placed': 'Order Placed',
            'Shipped': 'In Transit',
        }
        mapped_status = status_alias_map.get(new_status, new_status)

        provider = get_courier_provider()
        if not hasattr(order, 'shipment') or not order.shipment:
            provider.create_shipment(order)
            order.refresh_from_db()

        try:
            shipment = provider.update_status(
                order.shipment.tracking_number,
                mapped_status,
                location=location,
                note=note,
                courier_name=courier_name,
                custom_tracking_number=custom_tracking_number,
            )
        except ValueError as e:
            return Response({'detail': str(e)}, status=status.HTTP_400_BAD_REQUEST)

        order.refresh_from_db()

        # Send push/in-app notification to customer
        try:
            from common.models import Notification
            notify_loc = f" at {location}" if location else ""
            Notification.objects.create(
                user=order.user,
                title=f"Order Update: {mapped_status}",
                message=f"Order #{order.order_number} is now {mapped_status}{notify_loc}.",
                category='orders',
                icon='truck'
            )
        except Exception:
            pass

        return Response({
            'message': f'Fulfillment status updated to {mapped_status}',
            'order': self.get_serializer(order).data,
            'tracking': provider.get_tracking_info(shipment.tracking_number)
        })

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAdminUser])
    def update_fulfillment(self, request, pk=None):
        return self.update_status(request, pk=pk)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAdminUser])
    def simulate_tracking(self, request, pk=None):
        return self.update_status(request, pk=pk)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAdminUser])
    def reset_demo_tracking(self, request, pk=None):
        """
        Reset tracking to 'Order Placed' for demo purposes.
        """
        order = self.get_object()
        provider = get_courier_provider()
        if not hasattr(order, 'shipment') or not order.shipment:
            provider.create_shipment(order)
            order.refresh_from_db()

        shipment = provider.update_status(
            order.shipment.tracking_number,
            'Order Placed',
            location='Bengaluru Fulfillment Center',
            note='Simulation reset to Order Placed.'
        )
        order.refresh_from_db()
        return Response({
            'message': 'Demo tracking reset to Order Placed',
            'order': self.get_serializer(order).data,
            'tracking': provider.get_tracking_info(shipment.tracking_number)
        })

    @action(detail=True, methods=['get'], permission_classes=[permissions.AllowAny])
    def invoice(self, request, pk=None):
        """
        Generate a downloadable PDF invoice for an order.
        Supports Bearer auth or ?token=<jwt> for direct browser downloads.
        """
        import io
        from django.http import HttpResponse
        from rest_framework_simplejwt.authentication import JWTAuthentication

        user = request.user if getattr(request.user, 'is_authenticated', False) else None
        if user is None:
            token_str = request.query_params.get('token', '').strip()
            if token_str:
                try:
                    jwt_auth = JWTAuthentication()
                    validated = jwt_auth.get_validated_token(token_str)
                    user = jwt_auth.get_user(validated)
                except Exception:
                    user = None
        if user is None:
            return Response({'detail': 'Authentication required.'}, status=status.HTTP_401_UNAUTHORIZED)

        order = Order.objects.prefetch_related('items', 'returns').filter(pk=pk).first()
        if order is None:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)
        if not user.is_staff and order.user_id != user.id:
            return Response({'detail': 'Not allowed.'}, status=status.HTTP_403_FORBIDDEN)

        created_str = order.created_at.strftime('%d %b %Y, %I:%M %p')
        buf = io.BytesIO()
        try:
            from reportlab.lib import colors
            from reportlab.lib.pagesizes import A4
            from reportlab.pdfgen import canvas

            c = canvas.Canvas(buf, pagesize=A4)
            width, height = A4
            y = height - 50

            c.setFont('Helvetica-Bold', 22)
            c.setFillColor(colors.HexColor('#E11D48'))
            c.drawString(45, y, 'StyleHub')
            c.setFont('Helvetica', 10)
            c.setFillColor(colors.HexColor('#64748B'))
            c.drawString(45, y - 16, 'Tax Invoice / Order Receipt')

            c.setFillColor(colors.HexColor('#0F172A'))
            c.setFont('Helvetica-Bold', 11)
            c.drawRightString(width - 45, y, f'Order: {order.order_number}')
            c.setFont('Helvetica', 9)
            c.drawRightString(width - 45, y - 14, f'Date: {created_str}')
            c.drawRightString(width - 45, y - 28, f'Status: {order.order_status}')

            y -= 48
            c.setStrokeColor(colors.HexColor('#E2E8F0'))
            c.line(45, y, width - 45, y)
            y -= 22

            c.setFont('Helvetica-Bold', 10)
            c.drawString(45, y, 'Billed & Shipped To:')
            c.drawString(width / 2 + 10, y, 'Payment Details:')
            c.setFont('Helvetica', 9)
            y -= 15
            c.drawString(45, y, order.customer_name[:48])
            c.drawString(width / 2 + 10, y, f'Method: {order.payment_method}')
            y -= 14
            c.drawString(45, y, order.delivery_address[:55])
            c.drawString(width / 2 + 10, y, f'Payment Status: {order.payment_status}')
            y -= 14
            c.drawString(45, y, f'Phone: {order.phone}')
            c.drawString(width / 2 + 10, y, f'Tracking: {order.tracking_number}')

            y -= 30
            c.setFillColor(colors.HexColor('#F8FAFC'))
            c.rect(45, y - 6, width - 90, 22, fill=1, stroke=0)
            c.setFillColor(colors.HexColor('#475569'))
            c.setFont('Helvetica-Bold', 9)
            c.drawString(52, y + 2, 'Item')
            c.drawCentredString(width - 195, y + 2, 'Qty')
            c.drawRightString(width - 125, y + 2, 'Price')
            c.drawRightString(width - 52, y + 2, 'Total')
            y -= 22

            c.setFillColor(colors.HexColor('#0F172A'))
            for it in order.items.all():
                if y < 110:
                    c.showPage()
                    y = height - 50
                c.setFont('Helvetica-Bold', 9)
                c.drawString(52, y, it.product_name[:48])
                c.setFont('Helvetica', 9)
                c.drawCentredString(width - 195, y, str(it.quantity))
                c.drawRightString(width - 125, y, f'Rs.{it.price:.2f}')
                c.drawRightString(width - 52, y, f'Rs.{(it.price * it.quantity):.2f}')
                y -= 13
                c.setFillColor(colors.HexColor('#64748B'))
                c.setFont('Helvetica', 8)
                c.drawString(52, y, f'Size: {it.size} | Color: {it.color}')
                c.setFillColor(colors.HexColor('#0F172A'))
                y -= 16
                c.setStrokeColor(colors.HexColor('#F1F5F9'))
                c.line(45, y + 6, width - 45, y + 6)

            y -= 12
            c.setFont('Helvetica', 9)
            c.drawRightString(width - 140, y, 'Item Total:')
            c.drawRightString(width - 52, y, f'Rs.{order.item_total:.2f}')
            y -= 15
            c.drawRightString(width - 140, y, 'Discount:')
            c.drawRightString(width - 52, y, f'-Rs.{order.discount_amount:.2f}')
            y -= 15
            c.drawRightString(width - 140, y, 'Delivery Charges:')
            c.drawRightString(width - 52, y, f'Rs.{order.delivery_charges:.2f}')
            y -= 18
            c.setFont('Helvetica-Bold', 11)
            c.setFillColor(colors.HexColor('#E11D48'))
            c.drawRightString(width - 140, y, 'Grand Total:')
            c.drawRightString(width - 52, y, f'Rs.{order.total_amount:.2f}')

            c.save()
        except ImportError:
            from PIL import Image, ImageDraw
            img = Image.new('RGB', (1240, 1754), 'white')
            draw = ImageDraw.Draw(img)
            y = 70
            draw.text((60, y), f'StyleHub Invoice - {order.order_number}', fill=(225, 29, 72))
            y += 40
            draw.text((60, y), f'Date: {created_str} | Status: {order.order_status}', fill=(15, 23, 42))
            y += 35
            draw.text((60, y), f'Customer: {order.customer_name} | Phone: {order.phone}', fill=(15, 23, 42))
            y += 30
            draw.text((60, y), f'Address: {order.delivery_address}', fill=(71, 85, 105))
            y += 35
            draw.text((60, y), f'Payment: {order.payment_method} ({order.payment_status})', fill=(15, 23, 42))
            y += 45
            for it in order.items.all():
                draw.text((60, y), f'- {it.product_name} x{it.quantity} ({it.size}/{it.color}): Rs.{(it.price * it.quantity):.2f}', fill=(15, 23, 42))
                y += 30
            y += 20
            draw.text((60, y), f'Grand Total: Rs.{order.total_amount:.2f}', fill=(225, 29, 72))
            img.save(buf, format='PDF')

        pdf_bytes = buf.getvalue()
        clean_num = order.order_number.replace('#', '')
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        disposition = 'attachment' if request.query_params.get('download') == '1' else 'inline'
        response['Content-Disposition'] = f'{disposition}; filename="StyleHub-Invoice-{clean_num}.pdf"'
        return response


class ReturnRequestViewSet(viewsets.ModelViewSet):
    serializer_class = ReturnRequestSerializer
    permission_classes = [permissions.IsAuthenticated]
    http_method_names = ['get', 'post', 'head', 'options']

    def get_queryset(self):
        if self.request.user.is_staff:
            return ReturnRequest.objects.all().select_related('order', 'order_item').prefetch_related('timeline')
        return ReturnRequest.objects.filter(order__user=self.request.user).select_related('order', 'order_item').prefetch_related('timeline')

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        order_id = request.data.get('order_id')
        order_item_id = request.data.get('order_item_id')
        reason = request.data.get('reason', 'Size does not fit')
        issue_description = str(request.data.get('issue_description', '') or '').strip()[:500]
        resolution_type = str(request.data.get('resolution_type', 'Refund') or 'Refund').strip()
        if resolution_type not in ['Refund', 'Replacement', 'Exchange', 'Store Credit']:
            resolution_type = 'Refund'
        refund_method = str(request.data.get('refund_method', 'Original Payment Method') or 'Original Payment Method').strip()[:50]
        refund_account_details = str(request.data.get('refund_account_details', '') or '').strip()[:255]
        pickup_type = request.data.get('pickup_type', 'Pickup')
        pickup_address = str(request.data.get('pickup_address', '') or '').strip()[:500]
        pickup_date = str(request.data.get('pickup_date', '') or '').strip()[:50]
        pickup_time_slot = str(request.data.get('pickup_time_slot', '') or '').strip()[:50]
        if pickup_type not in ['Pickup', 'Drop at Store', 'Drop']:
            return Response({'detail': 'Choose Pickup or Drop at Store.'}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(reason, str) or not reason.strip() or len(reason.strip()) > 200:
            return Response({'detail': 'Choose a reason for the return.'}, status=status.HTTP_400_BAD_REQUEST)

        order = Order.objects.filter(id=order_id, user=request.user).first()
        if not order:
            return Response({'detail': 'Order not found'}, status=status.HTTP_404_NOT_FOUND)

        if order.order_status == 'Cancelled':
            return Response({'detail': 'Cancelled orders cannot be returned.'}, status=status.HTTP_400_BAD_REQUEST)
        if order.order_status == 'Delivered':
            delivered_at = order.updated_at
            try:
                delivered_event = order.shipment.milestones.filter(
                    status_step='Delivered', is_completed=True
                ).first()
                if delivered_event and delivered_event.timestamp:
                    delivered_at = delivered_event.timestamp
            except ShipmentTracking.DoesNotExist:
                pass
            if delivered_at < timezone.now() - timedelta(days=7):
                return Response({'detail': 'The 7-day return window for this order has expired.'}, status=status.HTTP_400_BAD_REQUEST)

        if not order_item_id:
            return Response({'detail': 'Choose the item you want to return.'}, status=status.HTTP_400_BAD_REQUEST)
        order_item = OrderItem.objects.select_for_update().filter(id=order_item_id, order=order).first()
        if not order_item:
            return Response({'detail': 'Order item not found'}, status=status.HTTP_404_NOT_FOUND)

        if order_item.return_requests.exclude(status__in=['Rejected', 'Cancelled']).exists():
            return Response({'detail': 'A return has already been requested for this item.'}, status=status.HTTP_409_CONFLICT)

        item_subtotal = order_item.price * order_item.quantity
        item_discount = (
            (order.discount_amount * item_subtotal / order.item_total).quantize(Decimal('0.01'))
            if order.item_total > 0 else Decimal('0.00')
        )
        refund_amount = max(Decimal('0.00'), item_subtotal - item_discount)

        return_obj = ReturnRequest.objects.create(
            order=order,
            order_item=order_item,
            reason=reason.strip(),
            issue_description=issue_description,
            resolution_type=resolution_type,
            refund_method=refund_method,
            refund_account_details=refund_account_details,
            pickup_type=pickup_type,
            pickup_address=pickup_address or order.delivery_address,
            pickup_date=pickup_date,
            pickup_time_slot=pickup_time_slot,
            status='Initiated',
            refund_amount=refund_amount
        )
        ReturnTimeline.objects.create(
            return_request=return_obj,
            status='Initiated',
            note='Return request submitted by customer.',
        )
        Notification.objects.create(
            user=order.user,
            title='Return request received',
            message=f'Return for {order_item.product_name} is under review. We will update you as it progresses.',
            category='orders',
            icon='rotate-ccw',
        )
        serializer = self.get_serializer(return_obj)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], permission_classes=[permissions.IsAdminUser])
    @transaction.atomic
    def update_status(self, request, pk=None):
        return_request = self.get_queryset().select_for_update().filter(pk=pk).first()
        if return_request is None:
            return Response({'detail': 'Return request not found.'}, status=status.HTTP_404_NOT_FOUND)
        new_status = request.data.get('status')
        allowed = ['Pickup Scheduled', 'Pickup Received', 'Refund Processed', 'Rejected']
        if new_status not in allowed:
            return Response({'detail': f"Choose one of: {', '.join(allowed)}."}, status=status.HTTP_400_BAD_REQUEST)
        if return_request.status in ['Refund Processed', 'Rejected', 'Cancelled']:
            return Response({'detail': 'This return request is already closed.'}, status=status.HTTP_409_CONFLICT)
        if new_status == 'Pickup Scheduled' and return_request.status != 'Initiated':
            return Response({'detail': 'Pickup can only be scheduled for a newly initiated return.'}, status=status.HTTP_400_BAD_REQUEST)
        if new_status == 'Pickup Received' and not (
            return_request.status == 'Pickup Scheduled'
            or (return_request.status == 'Initiated' and return_request.pickup_type.lower().startswith('drop'))
        ):
            return Response({'detail': 'Confirm receipt only after a pickup is scheduled or a drop-off is received.'}, status=status.HTTP_400_BAD_REQUEST)

        order = return_request.order
        recorded_status = new_status
        is_razorpay_order = (
            order.payment_method == 'Razorpay'
            or (bool(order.payment_reference) and str(order.payment_reference).startswith('pay_'))
        )
        if new_status == 'Refund Processed' and (
            return_request.resolution_type == 'Store Credit'
            or return_request.refund_method == 'Store Credit'
        ):
            if return_request.status != 'Pickup Received':
                return Response({'detail': 'Confirm receipt of the returned item before issuing store credit.'}, status=status.HTTP_400_BAD_REQUEST)
            from accounts.models import User as AccountUser, WalletTransaction
            locked_user = AccountUser.objects.select_for_update().get(pk=order.user_id)
            locked_user.wallet_balance = (locked_user.wallet_balance + return_request.refund_amount).quantize(Decimal('0.01'))
            locked_user.save(update_fields=['wallet_balance'])
            WalletTransaction.objects.create(
                user=locked_user,
                transaction_type='credit',
                amount=return_request.refund_amount,
                balance_after=locked_user.wallet_balance,
                description=f'Store credit refund for return #RR{return_request.id} ({order.order_number})',
                created_by=request.user,
            )
            return_request.gateway_refund_id = f'CREDIT-RR{return_request.id}'
        elif new_status == 'Refund Processed' and is_razorpay_order and request.data.get('manual_refund_confirmed') is not True:
            try:
                client = razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))
                if return_request.status == 'Pickup Received':
                    if not order.payment_reference:
                        return Response({'detail': 'No captured Razorpay payment is linked to this order.'}, status=status.HTTP_400_BAD_REQUEST)
                    refund = client.payment.refund(order.payment_reference, {
                        'amount': int(return_request.refund_amount * 100),
                        'notes': {'return_request_id': str(return_request.id)},
                    })
                    return_request.gateway_refund_id = str(refund.get('id', ''))
                    if refund.get('status') != 'processed':
                        recorded_status = 'Refund Pending'
                elif return_request.status == 'Refund Pending':
                    if not return_request.gateway_refund_id:
                        return Response({'detail': 'Refund reference is missing. Please contact support.'}, status=status.HTTP_409_CONFLICT)
                    refund = client.refund.fetch(return_request.gateway_refund_id)
                    if refund.get('status') != 'processed':
                        return Response(
                            {'detail': 'Razorpay is still processing this refund. The request will remain pending.'},
                            status=status.HTTP_202_ACCEPTED,
                        )
                else:
                    return Response({'detail': 'Confirm receipt of the returned item before issuing the refund.'}, status=status.HTTP_400_BAD_REQUEST)
            except Exception as e:
                print(f"[Razorpay Refund Error]: {e}")
                return Response({'detail': f'Razorpay could not process the refund: {e}'}, status=status.HTTP_502_BAD_GATEWAY)
        elif new_status == 'Refund Processed' and order.payment_method == 'Wallet':
            if return_request.status != 'Pickup Received':
                return Response({'detail': 'Confirm receipt of the returned item before confirming the refund.'}, status=status.HTTP_400_BAD_REQUEST)
            from accounts.models import User as AccountUser, WalletTransaction
            locked_user = AccountUser.objects.select_for_update().get(pk=order.user_id)
            locked_user.wallet_balance = (locked_user.wallet_balance + return_request.refund_amount).quantize(Decimal('0.01'))
            locked_user.save(update_fields=['wallet_balance'])
            WalletTransaction.objects.create(
                user=locked_user,
                transaction_type='credit',
                amount=return_request.refund_amount,
                balance_after=locked_user.wallet_balance,
                description=f'Refund for return #RR{return_request.id} ({order.order_number})',
                created_by=request.user,
            )
            return_request.gateway_refund_id = f'WALLET-RR{return_request.id}'
        elif new_status == 'Refund Processed':
            if return_request.status != 'Pickup Received':
                return Response({'detail': 'Confirm receipt of the returned item before confirming the refund.'}, status=status.HTTP_400_BAD_REQUEST)
            if request.data.get('manual_refund_confirmed') is not True:
                return Response(
                    {'detail': 'Transfer the refund manually, then confirm manual_refund_confirmed.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        return_request.status = recorded_status
        return_request.save(update_fields=['status', 'gateway_refund_id'])
        status_notes = {
            'Pickup Scheduled': 'Pickup has been scheduled for your return.',
            'Pickup Received': 'The returned item has been received and is being checked.',
            'Refund Pending': 'Razorpay accepted the refund request. The bank is still processing it.',
            'Refund Processed': f'Refund of ₹{return_request.refund_amount} has been processed.',
            'Rejected': 'The return request was rejected. Contact support if you need help.',
        }
        ReturnTimeline.objects.create(
            return_request=return_request,
            status=recorded_status,
            note=status_notes[recorded_status],
        )
        Notification.objects.create(
            user=order.user,
            title=f'Return update: {recorded_status}',
            message=f'{return_request.order_item.product_name}: {status_notes[recorded_status]}',
            category='orders',
            icon='rotate-ccw',
        )
        if recorded_status == 'Refund Pending':
            order.payment_status = 'Refund Pending'
            order.save(update_fields=['payment_status', 'updated_at'])
        elif recorded_status == 'Refund Processed':
            refunded = sum(
                (r.refund_amount for r in order.returns.filter(status='Refund Processed')),
                Decimal('0.00'),
            )
            net_paid = max(Decimal('0.00'), order.item_total - order.discount_amount)
            all_items_refunded = not order.items.exclude(
                return_requests__status='Refund Processed'
            ).exists()
            order.payment_status = 'Refunded' if (all_items_refunded or refunded >= net_paid) else 'Partially Refunded'
            order.save(update_fields=['payment_status', 'updated_at'])
        return Response(self.get_serializer(return_request).data)

    @action(detail=True, methods=['post'])
    @transaction.atomic
    def cancel_return(self, request, pk=None):
        return_request = self.get_queryset().select_for_update().filter(pk=pk).first()
        if return_request is None:
            return Response({'detail': 'Return request not found.'}, status=status.HTTP_404_NOT_FOUND)
        if not request.user.is_staff and return_request.order.user != request.user:
            return Response({'detail': 'Not allowed.'}, status=status.HTTP_403_FORBIDDEN)
        if return_request.status not in ['Initiated', 'Pickup Scheduled']:
            return Response(
                {'detail': f'Cannot cancel a return request in {return_request.status} status.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        return_request.status = 'Cancelled'
        return_request.save(update_fields=['status'])
        ReturnTimeline.objects.create(
            return_request=return_request,
            status='Cancelled',
            note='Return request cancelled by customer.',
        )
        Notification.objects.create(
            user=return_request.order.user,
            title='Return request cancelled',
            message=f'Return request for {return_request.order_item.product_name} has been cancelled.',
            category='orders',
            icon='x-circle',
        )
        return Response(self.get_serializer(return_request).data)
