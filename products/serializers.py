import re
from rest_framework import serializers
from .models import Category, SubCategory, Product, ProductImage, ProductColor, ProductSize, SizeGuide, Wishlist

def _resolve_media_url(serializer, url):
    if url and 'onrender.com/media/' in url:
        url = '/media/' + url.split('/media/', 1)[1]
    if url and (url.startswith('/media/') or url.startswith('media/')):
        path = '/' + url.lstrip('/')
        request = serializer.context.get('request')
        if request:
            return request.build_absolute_uri(path)
        from django.conf import settings
        base = getattr(settings, 'FRONTEND_URL', 'http://157.15.203.209').rstrip('/')
        return f"{base}{path}"
    return url


class SubCategorySerializer(serializers.ModelSerializer):
    slug = serializers.CharField(required=False, allow_blank=True)
    image_url = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = SubCategory
        fields = ('id', 'category', 'name', 'slug', 'image_url', 'item_count', 'display_order')

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['image_url'] = _resolve_media_url(self, ret.get('image_url'))
        return ret

    def create(self, validated_data):
        import re, base64, os, time
        from django.conf import settings
        if not validated_data.get('slug'):
            name = validated_data.get('name', 'sub')
            validated_data['slug'] = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')

        img = validated_data.get('image_url', '')
        if img and img.startswith('data:image'):
            try:
                header, b64_data = img.split(';base64,', 1)
                ext = '.png'
                if 'jpeg' in header or 'jpg' in header:
                    ext = '.jpg'
                sub_dir = os.path.join(settings.MEDIA_ROOT, 'subcategories')
                os.makedirs(sub_dir, exist_ok=True)
                filename = f"sub_{int(time.time())}{ext}"
                with open(os.path.join(sub_dir, filename), 'wb') as dest:
                    dest.write(base64.b64decode(b64_data))
                validated_data['image_url'] = f"{settings.MEDIA_URL}subcategories/{filename}"
            except Exception as e:
                print(f"Error saving subcategory image: {e}")
        return super().create(validated_data)

    def update(self, instance, validated_data):
        import base64, os, time
        from django.conf import settings
        img = validated_data.get('image_url', '')
        if img and img.startswith('data:image'):
            try:
                header, b64_data = img.split(';base64,', 1)
                ext = '.png'
                if 'jpeg' in header or 'jpg' in header:
                    ext = '.jpg'
                sub_dir = os.path.join(settings.MEDIA_ROOT, 'subcategories')
                os.makedirs(sub_dir, exist_ok=True)
                filename = f"sub_{instance.id}_{int(time.time())}{ext}"
                with open(os.path.join(sub_dir, filename), 'wb') as dest:
                    dest.write(base64.b64decode(b64_data))
                validated_data['image_url'] = f"{settings.MEDIA_URL}subcategories/{filename}"
            except Exception as e:
                print(f"Error updating subcategory image: {e}")
        return super().update(instance, validated_data)


class CategorySerializer(serializers.ModelSerializer):
    slug = serializers.CharField(required=False, allow_blank=True)
    image_url = serializers.CharField(required=False, allow_blank=True)
    subcategories = SubCategorySerializer(many=True, read_only=True)

    class Meta:
        model = Category
        fields = ('id', 'name', 'slug', 'image_url', 'icon', 'display_order', 'is_active', 'subcategories')

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['image_url'] = _resolve_media_url(self, ret.get('image_url'))
        return ret

    def create(self, validated_data):
        import re, base64, os, time
        from django.conf import settings
        if not validated_data.get('slug'):
            name = validated_data.get('name', 'cat')
            validated_data['slug'] = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')

        img = validated_data.get('image_url', '')
        if img and img.startswith('data:image'):
            try:
                header, b64_data = img.split(';base64,', 1)
                ext = '.png'
                if 'jpeg' in header or 'jpg' in header:
                    ext = '.jpg'
                cat_dir = os.path.join(settings.MEDIA_ROOT, 'categories')
                os.makedirs(cat_dir, exist_ok=True)
                filename = f"cat_{int(time.time())}{ext}"
                with open(os.path.join(cat_dir, filename), 'wb') as dest:
                    dest.write(base64.b64decode(b64_data))
                validated_data['image_url'] = f"{settings.MEDIA_URL}categories/{filename}"
            except Exception as e:
                print(f"Error saving category image: {e}")
        return super().create(validated_data)

    def update(self, instance, validated_data):
        import base64, os, time
        from django.conf import settings
        img = validated_data.get('image_url', '')
        if img and img.startswith('data:image'):
            try:
                header, b64_data = img.split(';base64,', 1)
                ext = '.png'
                if 'jpeg' in header or 'jpg' in header:
                    ext = '.jpg'
                cat_dir = os.path.join(settings.MEDIA_ROOT, 'categories')
                os.makedirs(cat_dir, exist_ok=True)
                filename = f"cat_{instance.id}_{int(time.time())}{ext}"
                with open(os.path.join(cat_dir, filename), 'wb') as dest:
                    dest.write(base64.b64decode(b64_data))
                validated_data['image_url'] = f"{settings.MEDIA_URL}categories/{filename}"
            except Exception as e:
                print(f"Error updating category image: {e}")
        return super().update(instance, validated_data)


class ProductImageSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductImage
        fields = ('id', 'image_url', 'is_primary')

    def to_representation(self, instance):
        ret = super().to_representation(instance)
        ret['image_url'] = _resolve_media_url(self, ret.get('image_url'))
        return ret


class ProductColorSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductColor
        fields = ('id', 'name', 'hex_code')


class ProductSizeSerializer(serializers.ModelSerializer):
    class Meta:
        model = ProductSize
        fields = ('id', 'size')


class ProductListSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    subcategory_name = serializers.CharField(source='subcategory.name', read_only=True)
    primary_image = serializers.SerializerMethodField()
    is_wishlisted = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = (
            'id', 'name', 'slug', 'category', 'category_name', 'subcategory', 'subcategory_name',
            'price', 'original_price', 'discount_percent', 'rating', 'review_count',
            'is_trending', 'is_new_arrival', 'in_stock', 'primary_image', 'is_wishlisted'
        )

    def get_primary_image(self, obj):
        # Performance: use prefetched images in memory to avoid N+1 SQL queries
        all_images = list(obj.images.all())
        img = next((i for i in all_images if getattr(i, 'is_primary', False)), None) or (all_images[0] if all_images else None)
        if not img or not img.image_url:
            return None
        url = img.image_url
        if url.startswith('/media/') or url.startswith('media/'):
            request = self.context.get('request')
            if request:
                return request.build_absolute_uri('/' + url.lstrip('/'))
            return f"/{url.lstrip('/')}"
        return url

    def get_is_wishlisted(self, obj):
        # Performance: cache user's wishlist IDs on request object to avoid N+1 SQL queries
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        cached_ids = getattr(request, '_cached_wishlist_product_ids', None)
        if cached_ids is None:
            cached_ids = set(Wishlist.objects.filter(user=request.user).values_list('product_id', flat=True))
            request._cached_wishlist_product_ids = cached_ids
        return obj.id in cached_ids


def _save_product_image_if_base64(product_id, raw_url, index=0):
    raw_url = (raw_url or '').strip()
    if not raw_url:
        return ''
    if raw_url.startswith('data:image'):
        try:
            import base64, os, time
            from django.conf import settings
            header, b64_data = raw_url.split(';base64,', 1)
            ext = '.png'
            if 'jpeg' in header or 'jpg' in header:
                ext = '.jpg'
            elif 'webp' in header:
                ext = '.webp'
            products_dir = os.path.join(settings.MEDIA_ROOT, 'products')
            os.makedirs(products_dir, exist_ok=True)
            filename = f'prod_{product_id}_{int(time.time() * 1000)}_{index}{ext}'
            filepath = os.path.join(products_dir, filename)
            with open(filepath, 'wb') as dest:
                dest.write(base64.b64decode(b64_data))
            return f'{settings.MEDIA_URL}products/{filename}'
        except Exception as e:
            print(f"Error saving product image: {e}")
    return raw_url


class ProductDetailSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source='category.name', read_only=True)
    subcategory_name = serializers.CharField(source='subcategory.name', read_only=True)
    images = ProductImageSerializer(many=True, read_only=True)
    colors = ProductColorSerializer(many=True, read_only=True)
    sizes = ProductSizeSerializer(many=True, read_only=True)
    is_wishlisted = serializers.SerializerMethodField()

    class Meta:
        model = Product
        fields = (
            'id', 'name', 'slug', 'category', 'category_name', 'subcategory', 'subcategory_name',
            'description', 'price', 'original_price', 'discount_percent', 'rating', 'review_count',
            'is_trending', 'is_new_arrival', 'in_stock', 'stock_quantity', 'images', 'colors', 'sizes',
            'is_wishlisted', 'created_at'
        )

    def get_is_wishlisted(self, obj):
        request = self.context.get('request')
        if not request or not request.user.is_authenticated:
            return False
        cached_ids = getattr(request, '_cached_wishlist_product_ids', None)
        if cached_ids is None:
            cached_ids = set(Wishlist.objects.filter(user=request.user).values_list('product_id', flat=True))
            request._cached_wishlist_product_ids = cached_ids
        return obj.id in cached_ids


class ProductCreateUpdateSerializer(serializers.ModelSerializer):
    slug = serializers.CharField(required=False, allow_blank=True)
    image_url = serializers.CharField(write_only=True, required=False, allow_blank=True)
    images = serializers.ListField(child=serializers.CharField(), write_only=True, required=False)
    colors = serializers.ListField(child=serializers.CharField(), write_only=True, required=False)
    sizes = serializers.ListField(child=serializers.CharField(), write_only=True, required=False)
    primary_image = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model = Product
        fields = (
            'id', 'name', 'slug', 'category', 'subcategory', 'description',
            'price', 'original_price', 'rating', 'is_trending', 'is_new_arrival',
            'in_stock', 'stock_quantity', 'image_url', 'images', 'colors', 'sizes', 'primary_image'
        )

    def get_primary_image(self, obj):
        img = obj.images.filter(is_primary=True).first() or obj.images.first()
        return _resolve_media_url(self, img.image_url) if img else None

    def create(self, validated_data):
        image_url = validated_data.pop('image_url', None)
        images = validated_data.pop('images', [])
        colors = validated_data.pop('colors', [])
        sizes = validated_data.pop('sizes', [])

        if not validated_data.get('slug'):
            name = validated_data.get('name', 'product')
            base_slug = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-')
            slug = base_slug
            counter = 1
            while Product.objects.filter(slug=slug).exists():
                slug = f"{base_slug}-{counter}"
                counter += 1
            validated_data['slug'] = slug

        product = Product.objects.create(**validated_data)

        ordered_inputs = []
        if images:
            ordered_inputs.extend([u for u in images if u and str(u).strip()])
        if image_url and image_url.strip() and image_url.strip() not in ordered_inputs:
            ordered_inputs.insert(0, image_url.strip())

        for idx, raw in enumerate(ordered_inputs):
            saved_url = _save_product_image_if_base64(product.id, raw, idx)
            if saved_url:
                ProductImage.objects.create(product=product, image_url=saved_url, is_primary=(idx == 0))

        # Fallback if no image was provided
        if not product.images.exists():
            ProductImage.objects.create(
                product=product,
                image_url='https://images.unsplash.com/photo-1515886657613-9f3515b0c78f?w=800',
                is_primary=True
            )

        # Handle colors
        if colors:
            for col in colors:
                ProductColor.objects.create(product=product, name=col, hex_code='#111111')
        else:
            ProductColor.objects.create(product=product, name='Black', hex_code='#111111')
            ProductColor.objects.create(product=product, name='Pink', hex_code='#F8BBD0')

        # Handle sizes
        if sizes:
            for sz in sizes:
                ProductSize.objects.create(product=product, size=sz)
        else:
            for sz in ['XS', 'S', 'M', 'L', 'XL']:
                ProductSize.objects.create(product=product, size=sz)

        return product

    def update(self, instance, validated_data):
        image_url = validated_data.pop('image_url', None)
        images = validated_data.pop('images', None)
        colors = validated_data.pop('colors', None)
        sizes = validated_data.pop('sizes', None)

        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        if images is not None:
            cleaned = [u.strip() for u in images if u and str(u).strip()]
            instance.images.all().delete()
            for idx, raw in enumerate(cleaned):
                saved_url = _save_product_image_if_base64(instance.id, raw, idx)
                if saved_url:
                    ProductImage.objects.create(product=instance, image_url=saved_url, is_primary=(idx == 0))
        elif image_url and image_url.strip():
            raw_url = _save_product_image_if_base64(instance.id, image_url, 0)
            primary_img = instance.images.filter(is_primary=True).first()
            if primary_img:
                primary_img.image_url = raw_url
                primary_img.save()
            else:
                ProductImage.objects.create(product=instance, image_url=raw_url, is_primary=True)

        return instance


class SizeGuideSerializer(serializers.ModelSerializer):
    class Meta:
        model = SizeGuide
        fields = '__all__'


class WishlistSerializer(serializers.ModelSerializer):
    product = ProductListSerializer(read_only=True)
    product_id = serializers.PrimaryKeyRelatedField(
        queryset=Product.objects.all(), source='product', write_only=True
    )

    class Meta:
        model = Wishlist
        fields = ('id', 'product', 'product_id', 'created_at')
