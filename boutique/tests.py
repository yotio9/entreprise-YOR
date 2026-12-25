import hashlib
import hmac
import json
import time
from datetime import timedelta
from decimal import Decimal
from io import BytesIO
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.error import HTTPError
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.test import SimpleTestCase, TestCase, override_settings
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .forms import ProductForm, RegistrationForm
from .email_backends import BrevoEmailBackend, BREVO_EMAIL_API_URL
from .image_sources import image_source_urls
from .models import (
    Category,
    Coupon,
    Favorite,
    Order,
    OrderChangeBatch,
    OrderChangeLog,
    OrderItem,
    Product,
    ProductChangeBatch,
    ReturnRequest,
    Review,
)
from .wave import create_checkout_session, create_merchant_payment_link

User = get_user_model()


class BrevoEmailBackendTests(SimpleTestCase):
    @override_settings(
        BREVO_API_KEY='test-api-key',
        DEFAULT_FROM_EMAIL='Yorwani <sender@example.test>',
        EMAIL_TIMEOUT=4,
    )
    @patch('boutique.email_backends.urlopen')
    def test_sends_plain_email_through_brevo_https_api(self, mock_urlopen):
        response = MagicMock()
        response.__enter__.return_value.status = 201
        mock_urlopen.return_value = response
        message = EmailMessage(
            subject='Commande reçue',
            body='Votre commande est enregistrée.\nMerci.',
            from_email=None,
            to=['Client test <client@example.test>'],
            reply_to=['Service client <support@example.test>'],
        )

        sent = BrevoEmailBackend().send_messages([message])

        self.assertEqual(sent, 1)
        request = mock_urlopen.call_args.args[0]
        self.assertEqual(request.full_url, BREVO_EMAIL_API_URL)
        self.assertEqual(request.get_header('Api-key'), 'test-api-key')
        payload = json.loads(request.data.decode('utf-8'))
        self.assertEqual(payload['sender'], {'email': 'sender@example.test', 'name': 'Yorwani'})
        self.assertEqual(payload['to'], [{'email': 'client@example.test', 'name': 'Client test'}])
        self.assertEqual(payload['textContent'], 'Votre commande est enregistrée.\nMerci.')
        self.assertNotIn('htmlContent', payload)
        self.assertEqual(
            payload['replyTo'],
            {'email': 'support@example.test', 'name': 'Service client'},
        )
        self.assertEqual(mock_urlopen.call_args.kwargs['timeout'], 4)

    @override_settings(BREVO_API_KEY='test-api-key', DEFAULT_FROM_EMAIL='sender@example.test')
    @patch('boutique.email_backends.urlopen')
    def test_sends_html_alternative_and_reports_brevo_http_errors(self, mock_urlopen):
        response = MagicMock()
        response.__enter__.return_value.status = 201
        mock_urlopen.return_value = response
        message = EmailMultiAlternatives(
            subject='Message HTML',
            body='Texte de secours',
            from_email=None,
            to=['client@example.test'],
        )
        message.attach_alternative('<p>Bonjour</p>', 'text/html')

        self.assertEqual(BrevoEmailBackend().send_messages([message]), 1)
        payload = json.loads(mock_urlopen.call_args.args[0].data.decode('utf-8'))
        self.assertEqual(payload['htmlContent'], '<p>Bonjour</p>')
        self.assertNotIn('textContent', payload)

        mock_urlopen.side_effect = HTTPError(
            BREVO_EMAIL_API_URL,
            400,
            'Bad Request',
            {},
            BytesIO(b'{"code":"invalid_parameter","message":"Sender email is invalid: test@example.com"}'),
        )
        with self.assertRaisesRegex(RuntimeError, 'HTTP status 400') as error:
            BrevoEmailBackend().send_messages([message])
        self.assertIn('invalid_parameter', str(error.exception))
        self.assertIn('[email redacted]', str(error.exception))
        self.assertNotIn('test@example.com', str(error.exception))


class ImageSourceTests(SimpleTestCase):
    @override_settings(
        SUPABASE_STORAGE_PUBLIC_BASE_URL=(
            'https://example.supabase.co/storage/v1/object/public/Yorwani-media'
        )
    )
    def test_storage_path_has_legacy_root_fallback_before_external_url(self):
        class StoredImage:
            name = 'products/shooting_tshirt_aquarius.png'
            url = (
                'https://example.supabase.co/storage/v1/object/public/'
                'Yorwani-media/products/shooting_tshirt_aquarius.png'
            )

        sources = image_source_urls(
            StoredImage(), 'https://images.example.test/fallback.png'
        )

        self.assertEqual(sources, [
            'https://example.supabase.co/storage/v1/object/public/'
            'Yorwani-media/products/shooting_tshirt_aquarius.png',
            'https://example.supabase.co/storage/v1/object/public/'
            'Yorwani-media/shooting_tshirt_aquarius.png',
            'https://images.example.test/fallback.png',
        ])

    @override_settings(
        SUPABASE_STORAGE_PUBLIC_BASE_URL=(
            'https://example.supabase.co/storage/v1/object/public/Yorwani-media'
        )
    )
    def test_missing_storage_object_keeps_root_and_external_fallbacks(self):
        class MissingImage:
            name = 'products/missing shirt.png'

            @property
            def url(self):
                raise ValueError('The local file is missing.')

        sources = image_source_urls(MissingImage(), 'https://images.example.test/valid.png')

        self.assertEqual(sources, [
            'https://example.supabase.co/storage/v1/object/public/'
            'Yorwani-media/products/missing%20shirt.png',
            'https://example.supabase.co/storage/v1/object/public/'
            'Yorwani-media/missing%20shirt.png',
            'https://images.example.test/valid.png',
        ])

    @override_settings(
        SUPABASE_STORAGE_PUBLIC_BASE_URL=(
            'https://example.supabase.co/storage/v1/object/public/Yorwani-media'
        )
    )
    def test_local_media_path_falls_back_to_public_supabase_object(self):
        class LocalImage:
            name = 'products/photo.png'
            url = '/media/products/photo.png'

        self.assertEqual(image_source_urls(LocalImage()), [
            '/media/products/photo.png',
            'https://example.supabase.co/storage/v1/object/public/'
            'Yorwani-media/products/photo.png',
            'https://example.supabase.co/storage/v1/object/public/'
            'Yorwani-media/photo.png',
        ])

    def test_non_http_external_urls_are_ignored(self):
        self.assertEqual(image_source_urls(None, 'javascript:alert(1)'), [])


class WaveOrderEmailTemplateTests(SimpleTestCase):
    def test_wave_order_received_email_includes_payment_link_and_manual_24_hour_confirmation(self):
        order = SimpleNamespace(
            customer_name='Client test',
            reference='YR-TEST',
            get_payment_method_display=lambda: 'Wave maintenant',
            items=SimpleNamespace(all=lambda: []),
            total=25000,
            payment_method='wave',
            wave_launch_url='https://pay.wave.com/example?amount=25000',
            wave_checkout_id='',
            address='Adresse test',
            city='Ville test',
        )

        body = render_to_string('boutique/emails/order_received.txt', {
            'order': order,
            'store_url': 'https://yorwani.example/',
            'order_url': 'https://yorwani.example/commande/YR-TEST/',
            'orders_url': 'https://yorwani.example/compte/commandes/',
        })

        self.assertIn(order.wave_launch_url, body)
        self.assertIn('sous 24 heures', body)
        self.assertIn('vérifierons manuellement la réception du paiement', body)


class HeaderNavigationTests(SimpleTestCase):
    def test_customer_menu_shows_active_categories_and_keeps_logout_in_account(self):
        user = SimpleNamespace(
            is_authenticated=True,
            is_superuser=False,
            email='client@example.test',
            get_full_name=lambda: 'Client test',
        )
        category = SimpleNamespace(name='Femme', slug='femme')

        html = render_to_string('boutique/base.html', {
            'user': user,
            'cart_count': 0,
            'BRAND_LOGO_URL': '',
            'navigation_categories': [category],
        })

        self.assertIn('aria-controls="mobile-navigation"', html)
        self.assertIn('href="/collection/?categorie=femme"', html)
        self.assertIn('Mon espace', html)
        self.assertIn('class="header-icon account-icon"', html)
        self.assertIn('class="header-icon favorites-icon"', html)
        self.assertIn('class="header-icon bag-icon"', html)
        self.assertNotIn('Se déconnecter', html)

    def test_admin_menu_has_dashboard_sections_and_logout(self):
        user = SimpleNamespace(
            is_authenticated=True,
            is_superuser=True,
            email='admin@example.test',
            get_full_name=lambda: 'Admin test',
        )

        html = render_to_string('boutique/base.html', {
            'user': user,
            'cart_count': 0,
            'BRAND_LOGO_URL': '',
            'navigation_categories': [],
        })

        self.assertIn('Vue d’ensemble', html)
        self.assertIn('Articles', html)
        self.assertIn('Collections', html)
        self.assertIn('action="/deconnexion/"', html)
        self.assertIn('Espace Maison', html)

    def test_header_contact_menu_has_company_whatsapp_and_email(self):
        user = SimpleNamespace(
            is_authenticated=False,
            is_superuser=False,
            email='',
            get_full_name=lambda: '',
        )

        html = render_to_string('boutique/base.html', {
            'user': user,
            'cart_count': 0,
            'BRAND_LOGO_URL': '',
            'navigation_categories': [],
        })

        self.assertIn('<summary>Nous contacter</summary>', html)
        self.assertIn('https://wa.me/225718286188', html)
        self.assertIn('0718286188', html)
        self.assertIn('mailto:yorwani397@gmail.com', html)


class StorefrontTests(TestCase):
    def setUp(self):
        self.category = Category.objects.create(name='Prêt-à-porter')
        self.product = Product.objects.create(
            category=self.category,
            name='Robe Awa',
            description='Une silhouette contemporaine.',
            price='25000.00',
            sizes=['S', 'M'],
            stock=4,
        )
        self.customer = User.objects.create_user(
            username='client@example.com',
            email='client@example.com',
            password='MotDePasseSolide123!',
            first_name='Awa',
            last_name='Diallo',
        )
        self.admin = User.objects.create_superuser(
            username='PDGyann',
            email='owner@example.com',
            password='MotDePasseSolide123!',
        )

    def test_storefront_templates_render(self):
        urls = (
            reverse('accueil'),
            reverse('catalogue'),
            reverse('produit', args=[self.product.slug]),
            reverse('panier'),
        )
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'boutique/img/favicon.png')
                self.assertContains(response, 'boutique/img/logo-nom-transparent.png')
                self.assertContains(response, 'boutique/img/logo-entier-transparent.png')
                if url == reverse('produit', args=[self.product.slug]):
                    self.assertContains(response, 'product-image-zoom')

    @override_settings(
        STORAGES={
            'default': {'BACKEND': 'django.core.files.storage.InMemoryStorage'},
            'staticfiles': {'BACKEND': 'whitenoise.storage.CompressedStaticFilesStorage'},
        },
        SUPABASE_STORAGE_PUBLIC_BASE_URL=(
            'https://example.supabase.co/storage/v1/object/public/Yorwani-media'
        ),
    )
    def test_admin_upload_saves_product_and_gallery_images_and_renders_fallback_urls(self):
        image_buffer = BytesIO()
        Image.new('RGB', (2, 2), color='purple').save(image_buffer, format='PNG')
        image_bytes = image_buffer.getvalue()
        main_image = SimpleUploadedFile('new-shirt.png', image_bytes, content_type='image/png')
        gallery_image = SimpleUploadedFile('new-shirt-detail.png', image_bytes, content_type='image/png')
        self.client.force_login(self.admin)

        response = self.client.post(reverse('admin_article_nouveau'), {
            'category': str(self.category.pk),
            'name': 'T-shirt de test avec image',
            'description': 'Image de vérification du formulaire.',
            'price': '18000.00',
            'stock': '3',
            'sizes': 'S, M',
            'is_active': 'on',
            'image': main_image,
            'gallery': [gallery_image],
        })

        self.assertRedirects(response, reverse('admin_articles'))
        product = Product.objects.get(name='T-shirt de test avec image')
        gallery = product.images.get()
        self.assertEqual(product.image.name, 'products/new-shirt.png')
        self.assertEqual(gallery.image.name, 'products/gallery/new-shirt-detail.png')
        self.assertTrue(product.image.storage.exists(product.image.name))
        self.assertTrue(gallery.image.storage.exists(gallery.image.name))

        edit_response = self.client.get(reverse('admin_article_modifier', args=[product.pk]))
        self.assertContains(edit_response, 'products/new-shirt.png')
        self.assertContains(edit_response, 'data-image-fallbacks=')
        storefront_response = self.client.get(reverse('produit', args=[product.slug]))
        self.assertContains(storefront_response, 'data-image-fallbacks=')
        self.assertContains(
            storefront_response,
            'https://example.supabase.co/storage/v1/object/public/Yorwani-media/new-shirt.png',
        )
        self.assertContains(
            storefront_response,
            'https://example.supabase.co/storage/v1/object/public/'
            'Yorwani-media/new-shirt-detail.png',
        )

    def test_horosco_collection_groups_products_by_zodiac_sign(self):
        horosco = Category.objects.create(name='Horosco')
        Product.objects.create(
            category=horosco,
            name='Robe du Lion',
            description='Une robe solaire.',
            price='35000.00',
            stock=2,
            zodiac_sign=Product.ZodiacSign.LEO,
        )
        Product.objects.create(
            category=horosco,
            name='Robe du Bélier',
            description='Une robe pleine de caractère.',
            price='35000.00',
            stock=2,
            zodiac_sign=Product.ZodiacSign.ARIES,
        )

        response = self.client.get(reverse('catalogue'), {'categorie': horosco.slug})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'COLLECTION HOROSCO')
        self.assertContains(response, 'name="signe"')
        self.assertContains(response, 'Robe du Bélier')
        self.assertContains(response, 'Robe du Lion')
        self.assertLess(
            response.content.index('<h2>Bélier</h2>'.encode()),
            response.content.index(b'<h2>Lion</h2>'),
        )
        sign_response = self.client.get(
            reverse('catalogue'),
            {'categorie': horosco.slug, 'signe': Product.ZodiacSign.LEO},
        )
        self.assertContains(sign_response, 'Robe du Lion')
        self.assertNotContains(sign_response, 'Robe du Bélier')

    def test_horosco_personalization_is_optional_and_has_its_own_page(self):
        horosco = Category.objects.create(name='Horosco')
        self.product.category = horosco
        self.product.zodiac_sign = Product.ZodiacSign.LEO
        self.product.color = 'Bleu nuit et or'
        self.product.save()

        detail = self.client.get(reverse('produit', args=[self.product.slug]))
        self.assertContains(detail, 'Personnaliser cette pièce (facultatif)')
        self.assertContains(detail, 'Inspiré du signe')
        self.assertNotContains(detail, 'name="personalized_sign"')
        for size in ('XS', 'S', 'M', 'L', 'XL', 'XXL', 'XXXL'):
            self.assertContains(detail, f'value="{size}"')

        personalization_page = self.client.get(
            reverse('article_personnaliser', args=[self.product.slug])
        )
        self.assertEqual(len(personalization_page.context['personalization_colors']), 41)
        self.assertContains(personalization_page, self.product.name)
        self.assertContains(personalization_page, 'value="XXXL"')
        self.assertContains(personalization_page, 'value="Gray"')
        self.assertContains(personalization_page, 'value="Marron"')
        self.assertContains(personalization_page, 'value="Kaki"')
        self.assertContains(personalization_page, 'value="Or"')
        self.assertContains(personalization_page, 'value="Orange"')
        self.assertContains(personalization_page, 'value="Bleu ciel"')
        self.assertContains(personalization_page, 'value="Bleu marine"')
        self.assertContains(personalization_page, 'value="Vert sauge"')
        self.assertContains(personalization_page, 'value="Vert émeraude"')
        self.assertContains(personalization_page, 'value="Argent"')
        self.assertContains(personalization_page, 'Votre taille')
        self.assertContains(personalization_page, 'Signe choisi pour ce modèle')
        self.assertNotContains(personalization_page, 'name="personalized_sign"')

        standard_add_response = self.client.post(reverse('panier_ajouter'), {
            'product_id': self.product.pk,
            'size': 'XL',
            'quantity': '1',
        })
        self.assertEqual(standard_add_response.status_code, 200)

        unsupported_size_response = self.client.post(reverse('panier_ajouter'), {
            'product_id': self.product.pk,
            'size': 'XXXXL',
            'quantity': '1',
        })
        self.assertEqual(unsupported_size_response.status_code, 400)

        add_response = self.client.post(reverse('panier_ajouter'), {
            'product_id': self.product.pk,
            'size': 'XXXL',
            'quantity': '1',
            'customization_requested': '1',
            'color_primary': 'Or',
            'color_secondary': 'Gray',
        })
        self.assertEqual(add_response.status_code, 200)
        self.assertContains(self.client.get(reverse('panier')), 'Lion')

        invalid_color_response = self.client.post(reverse('panier_ajouter'), {
            'product_id': self.product.pk,
            'size': 'XXXL',
            'quantity': '1',
            'customization_requested': '1',
            'color_primary': '#c9a45c',
            'color_secondary': 'Gray',
        })
        self.assertEqual(invalid_color_response.status_code, 400)

        add_customized_response = self.client.post(reverse('panier_ajouter'), {
            'product_id': self.product.pk,
            'size': 'XXXL',
            'quantity': '1',
            'customization_requested': '1',
            'color_primary': 'Or',
            'color_secondary': 'Gray',
        })
        self.assertEqual(add_customized_response.status_code, 200)
        self.assertContains(self.client.get(reverse('panier')), 'Lion')
        self.assertContains(self.client.get(reverse('panier')), 'Or')
        self.assertContains(self.client.get(reverse('panier')), 'Gray')

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ORDER_NOTIFICATION_EMAIL='owner@example.com',
    )
    def test_horosco_personalization_is_saved_on_order_and_in_emails(self):
        horosco = Category.objects.create(name='Horosco')
        self.product.category = horosco
        self.product.zodiac_sign = Product.ZodiacSign.LEO
        self.product.color = 'Bleu nuit et or'
        self.product.save()
        self.client.force_login(self.customer)

        personalization_page = self.client.get(
            reverse('article_personnaliser', args=[self.product.slug])
        )
        self.assertContains(personalization_page, 'Bleu nuit et or')

        response = self.client.post(reverse('panier_ajouter'), {
            'product_id': self.product.pk,
            'size': 'XXXL',
            'quantity': '1',
            'customization_requested': '1',
            'color_primary': 'Or',
            'color_secondary': 'Gray',
        })
        self.assertEqual(response.status_code, 200)

        checkout_response = self.client.post(reverse('commande'), {
            'phone': '0712345678',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': Order.PaymentMethod.CASH_ON_DELIVERY,
        })
        order = Order.objects.get(user=self.customer)
        item = order.items.get()
        self.assertEqual(item.personalization, {
            'product_sign_label': 'Lion',
            'product_color': 'Bleu nuit et or',
            'sign': Product.ZodiacSign.LEO,
            'sign_label': 'Lion',
            'color_primary': 'Or',
            'color_secondary': 'Gray',
        })
        self.assertEqual(checkout_response.status_code, 302)
        self.assertContains(self.client.get(reverse('commande_detail', args=[order.reference])), 'Lion')
        self.assertIn('modèle : signe Lion ; couleur(s) Bleu nuit et or', mail.outbox[0].body)
        self.assertIn(
            'personnalisation demandée : signe Lion ; couleurs Or et Gray',
            mail.outbox[0].body,
        )
        self.assertIn(
            'Personnalisation du client : signe Lion ; couleur principale Or ; couleur secondaire Gray',
            mail.outbox[1].body,
        )
        self.assertNotIn('Détails du modèle', mail.outbox[1].body)
        self.assertIn('(taille XXXL)', mail.outbox[1].body)
        self.assertEqual(mail.outbox[1].to, ['owner@example.com'])
        self.assertEqual(item.product, self.product)
        self.assertEqual(item.product_name, self.product.name)
        self.assertEqual(item.size, 'XXXL')

    def test_horosco_customization_only_asks_for_sign_when_product_has_none(self):
        horosco = Category.objects.create(name='Horosco')
        self.product.category = horosco
        self.product.zodiac_sign = ''
        self.product.save()

        page = self.client.get(reverse('article_personnaliser', args=[self.product.slug]))
        self.assertContains(page, 'name="personalized_sign"')

        missing_sign = self.client.post(reverse('panier_ajouter'), {
            'product_id': self.product.pk,
            'size': 'M',
            'quantity': '1',
            'customization_requested': '1',
            'color_primary': 'Or',
            'color_secondary': 'Gray',
        })
        self.assertEqual(missing_sign.status_code, 400)

        selected_sign = self.client.post(reverse('panier_ajouter'), {
            'product_id': self.product.pk,
            'size': 'M',
            'quantity': '1',
            'customization_requested': '1',
            'personalized_sign': Product.ZodiacSign.CANCER,
            'color_primary': 'Or',
            'color_secondary': 'Gray',
        })
        self.assertEqual(selected_sign.status_code, 200)
        self.assertContains(self.client.get(reverse('panier')), 'Cancer')

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ORDER_NOTIFICATION_EMAIL='owner@example.com',
    )
    def test_default_horosco_product_details_are_in_order_emails_without_customization(self):
        horosco = Category.objects.create(name='Horosco')
        self.product.category = horosco
        self.product.zodiac_sign = Product.ZodiacSign.LEO
        self.product.color = 'Ivoire et bronze'
        self.product.save()
        self.client.force_login(self.customer)

        add_response = self.client.post(reverse('panier_ajouter'), {
            'product_id': self.product.pk,
            'size': 'M',
            'quantity': '1',
        })
        self.assertEqual(add_response.status_code, 200)

        response = self.client.post(reverse('commande'), {
            'phone': '0712345678',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': Order.PaymentMethod.CASH_ON_DELIVERY,
        })

        self.assertEqual(response.status_code, 302)
        order = Order.objects.get(user=self.customer)
        self.assertEqual(order.items.get().personalization, {
            'product_sign_label': 'Lion',
            'product_color': 'Ivoire et bronze',
        })
        self.assertIn('modèle : signe Lion ; couleur(s) Ivoire et bronze', mail.outbox[0].body)
        self.assertIn('Détails du modèle : signe Lion ; couleur(s) Ivoire et bronze', mail.outbox[1].body)
        self.assertNotIn('personnalisation demandée', mail.outbox[0].body)

    def test_owner_dashboard_renders(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Vue d’ensemble')

    def test_customer_dashboard_renders_product_card_for_favorite(self):
        Favorite.objects.create(user=self.customer, product=self.product)
        self.client.force_login(self.customer)

        response = self.client.get(reverse('espace_client'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, reverse('produit', args=[self.product.slug]))
        self.assertContains(response, self.product.name)

    def test_account_name_links_to_client_space(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('accueil'))

        self.assertContains(
            response,
            f'href="{reverse("espace_client")}">{self.customer.get_full_name()}</a>',
        )

    def test_account_name_links_to_admin_space(self):
        self.client.force_login(self.admin)

        response = self.client.get(reverse('accueil'))

        self.assertContains(
            response,
            f'href="{reverse("dashboard")}">{self.admin.get_full_name() or self.admin.email}</a>',
        )

    def test_customer_dashboard_handles_favorite_with_empty_slug(self):
        self.product.slug = ''
        self.product.save(update_fields=['slug'])
        Favorite.objects.create(user=self.customer, product=self.product)
        self.client.force_login(self.customer)

        response = self.client.get(reverse('espace_client'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.product.name)

    @override_settings(
        SUPABASE_STORAGE_PUBLIC_BASE_URL=(
            'https://example.supabase.co/storage/v1/object/public/Yorwani-media'
        )
    )
    def test_collection_image_and_products_can_be_added_and_shown_on_home(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            image_buffer = BytesIO()
            Image.new('RGB', (2, 2), color='purple').save(image_buffer, format='PNG')
            upload = SimpleUploadedFile(
                'collection.png', image_buffer.getvalue(), content_type='image/png'
            )
            self.client.force_login(self.admin)

            response = self.client.post(reverse('admin_collection_nouvelle'), {
                'name': 'Astrologie',
                'description': 'Collection des signes',
                'is_active': 'on',
                'products': [str(self.product.pk)],
                'image': upload,
            })

            self.assertRedirects(response, reverse('admin_collections'))
            category = Category.objects.get(name='Astrologie')
            self.product.refresh_from_db()
            self.assertTrue(category.image.name.startswith('collections/'))
            self.assertEqual(self.product.category_id, category.pk)

            home_response = self.client.get(reverse('accueil'))
            self.assertContains(home_response, 'Astrologie')
            self.assertContains(home_response, category.image.url)
            self.assertContains(
                home_response,
                'https://example.supabase.co/storage/v1/object/public/'
                'Yorwani-media/collection.png',
            )

    def test_collection_page_adds_new_product_to_that_collection(self):
        self.client.force_login(self.admin)
        collection_url = reverse('admin_collection_detail', args=[self.category.pk])
        list_response = self.client.get(reverse('admin_collections'))
        self.assertContains(list_response, collection_url)
        collection_response = self.client.get(collection_url)
        self.assertContains(collection_response, self.product.name)
        add_article_url = f'{reverse("admin_article_nouveau")}?category={self.category.pk}'
        self.assertContains(collection_response, add_article_url)

        form_response = self.client.get(add_article_url)
        self.assertEqual(form_response.status_code, 200)
        self.assertContains(form_response, f'<option value="{self.category.pk}" selected')

        response = self.client.post(add_article_url, {
            'category': str(self.category.pk),
            'name': 'T-shirt signe du Lion',
            'description': 'Un nouvel article de la collection.',
            'price': '18000.00',
            'stock': '5',
            'sizes': 'S, M',
            'is_active': 'on',
        })

        self.assertRedirects(response, collection_url)
        product = Product.objects.get(name='T-shirt signe du Lion')
        self.assertEqual(product.category_id, self.category.pk)

    def test_admin_accounting_totals_received_and_outstanding_money(self):
        base_order = {
            'user': self.customer,
            'customer_name': 'Awa Diallo',
            'customer_email': self.customer.email,
            'phone': '0712345678',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
        }
        paid_order = Order.objects.create(
            **base_order,
            payment_status=Order.PaymentStatus.CONFIRMED,
            subtotal='30000.00',
            shipping_fee='1000.00',
            discount_amount='1000.00',
        )
        wave_pending_order = Order.objects.create(
            **base_order,
            payment_status=Order.PaymentStatus.PENDING,
            payment_method=Order.PaymentMethod.WAVE,
            subtotal='15000.00',
            shipping_fee='1000.00',
        )
        cash_due_order = Order.objects.create(
            **base_order,
            payment_status=Order.PaymentStatus.DUE_ON_DELIVERY,
            payment_method=Order.PaymentMethod.CASH_ON_DELIVERY,
            subtotal='5000.00',
            shipping_fee='500.00',
        )
        cancelled_order = Order.objects.create(
            **base_order,
            payment_status=Order.PaymentStatus.CONFIRMED,
            status=Order.Status.CANCELLED,
            subtotal='80000.00',
        )
        self.client.force_login(self.admin)

        response = self.client.get(reverse('admin_comptabilite'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '30000 FCFA')
        self.assertContains(response, '16000 FCFA')
        self.assertContains(response, '5500 FCFA')
        self.assertContains(response, '21500 FCFA')
        self.assertContains(response, wave_pending_order.reference)
        self.assertContains(response, cash_due_order.reference)
        self.assertNotContains(response, cancelled_order.reference)

    def test_accounting_export_is_private_and_contains_net_order_values(self):
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            payment_status=Order.PaymentStatus.CONFIRMED,
            subtotal='25000.00',
            discount_amount='2500.00',
        )
        self.client.force_login(self.customer)
        denied = self.client.get(reverse('admin_comptabilite_export'))
        self.assertEqual(denied.status_code, 302)

        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin_comptabilite_export'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'text/csv; charset=utf-8')
        self.assertIn(order.reference, response.content.decode('utf-8-sig'))
        self.assertIn('22500', response.content.decode('utf-8-sig'))

    def test_customer_cannot_view_admin_accounting(self):
        self.client.force_login(self.customer)

        response = self.client.get(reverse('admin_comptabilite'))

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('connexion'), response.url)

    def test_admin_order_pages_show_customer_delivery_location(self):
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins, Riviera 3',
            city='Cocody, Abidjan',
            subtotal='25000.00',
        )
        self.client.force_login(self.admin)

        list_response = self.client.get(reverse('admin_commandes'))
        self.assertContains(list_response, 'Rue des Jardins, Riviera 3')
        self.assertContains(list_response, 'Cocody, Abidjan')

        detail_response = self.client.get(reverse('admin_commande_detail', args=[order.reference]))
        self.assertContains(detail_response, 'ADRESSE DE RÉSIDENCE / LIVRAISON')
        self.assertContains(detail_response, 'Rue des Jardins, Riviera 3')
        self.assertContains(detail_response, 'Cocody, Abidjan')

    def test_admin_order_deletion_preview_is_read_only(self):
        coupon = Coupon.objects.create(code='TEST10', discount_value='10')
        coupon.uses_count = 2
        coupon.save(update_fields=['uses_count'])
        self.customer.loyalty_points = 20
        self.customer.save(update_fields=['loyalty_points'])
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            subtotal='50000.00',
            coupon=coupon,
            loyalty_points_used=5,
            loyalty_points_awarded=10,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            quantity=2,
            unit_price='25000.00',
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            quantity=1,
            unit_price='25000.00',
        )
        self.client.force_login(self.admin)

        preview = self.client.get(reverse('admin_commande_supprimer', args=[order.reference]))

        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, '4 → 7')
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 4)
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())

    def test_admin_deletion_restores_stock_but_not_coupon_uses_or_loyalty_points(self):
        coupon = Coupon.objects.create(code='TEST20', discount_value='20', uses_count=3)
        self.customer.loyalty_points = 20
        self.customer.save(update_fields=['loyalty_points'])
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            subtotal='25000.00',
            coupon=coupon,
            loyalty_points_used=5,
            loyalty_points_awarded=10,
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            quantity=2,
            unit_price='25000.00',
        )
        return_request = ReturnRequest.objects.create(order=order, reason='Commande de test')
        self.client.force_login(self.admin)

        response = self.client.post(
            reverse('admin_commande_supprimer', args=[order.reference]),
        )

        self.assertRedirects(response, reverse('admin_commandes'))
        self.product.refresh_from_db()
        coupon.refresh_from_db()
        self.customer.refresh_from_db()
        self.assertEqual(self.product.stock, 6)
        self.assertEqual(coupon.uses_count, 3)
        self.assertEqual(self.customer.loyalty_points, 20)
        self.assertFalse(Order.objects.filter(pk=order.pk).exists())
        self.assertFalse(ReturnRequest.objects.filter(pk=return_request.pk).exists())

    def test_admin_cannot_delete_order_with_protected_audit_history(self):
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            subtotal='25000.00',
        )
        OrderItem.objects.create(
            order=order,
            product=self.product,
            product_name=self.product.name,
            quantity=2,
            unit_price='25000.00',
        )
        batch = OrderChangeBatch.objects.create(
            fingerprint='a' * 64,
            operation='update',
        )
        OrderChangeLog.objects.create(
            batch=batch,
            order=order,
            reference_snapshot=order.reference,
        )
        self.client.force_login(self.admin)

        preview = self.client.get(reverse('admin_commande_supprimer', args=[order.reference]))

        self.assertContains(preview, 'historique d’audit')
        self.assertNotContains(preview, 'name="confirm_reference"')

        response = self.client.post(
            reverse('admin_commande_supprimer', args=[order.reference]),
        )

        self.assertRedirects(response, reverse('admin_commande_detail', args=[order.reference]))
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 4)
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_admin_can_send_wave_generated_payment_link_to_customer(self):
        mail.outbox.clear()
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            subtotal='25000.00',
        )
        self.client.force_login(self.admin)
        payment_url = 'https://pay.wave.com/c/merchant-generated-link?a=25000&c=XOF'

        response = self.client.post(reverse('admin_lien_wave', args=[order.reference]), {
            'wave_payment_url': payment_url,
        })

        self.assertRedirects(response, reverse('admin_commande_detail', args=[order.reference]))
        order.refresh_from_db()
        self.assertEqual(order.wave_launch_url, payment_url)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.customer.email])
        self.assertIn(payment_url, mail.outbox[0].body)
        self.assertIn('25000 FCFA', mail.outbox[0].body)
        self.assertNotIn('/maison/commandes/', mail.outbox[0].body)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_admin_payment_link_rejects_non_wave_domains(self):
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            subtotal='25000.00',
        )
        self.client.force_login(self.admin)

        response = self.client.post(reverse('admin_lien_wave', args=[order.reference]), {
            'wave_payment_url': 'https://example.com/fake-wave-payment',
        })

        self.assertRedirects(response, reverse('admin_commande_detail', args=[order.reference]))
        order.refresh_from_db()
        self.assertFalse(order.wave_launch_url)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_admin_shipment_updates_email_tracking_and_customer_can_request_return(self):
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            payment_method=Order.PaymentMethod.WAVE,
            payment_status=Order.PaymentStatus.CONFIRMED,
            status=Order.Status.CONFIRMED,
            subtotal='25000.00',
        )
        mail.outbox.clear()
        self.client.force_login(self.admin)

        shipped_response = self.client.post(reverse('admin_expedition', args=[order.reference]), {
            'status': Order.Status.SHIPPED,
            'shipping_carrier': 'Yorwani Express',
            'tracking_number': 'YR-2026-001',
        })

        self.assertRedirects(shipped_response, reverse('admin_commande_detail', args=[order.reference]))
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.SHIPPED)
        self.assertEqual(order.tracking_number, 'YR-2026-001')
        self.assertIn('YR-2026-001', mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, [self.customer.email])

        delivered_response = self.client.post(reverse('admin_expedition', args=[order.reference]), {
            'status': Order.Status.DELIVERED,
            'shipping_carrier': 'Yorwani Express',
            'tracking_number': 'YR-2026-001',
        })
        self.assertRedirects(delivered_response, reverse('admin_commande_detail', args=[order.reference]))
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.DELIVERED)
        self.assertIsNotNone(order.delivered_at)
        self.assertEqual(len(mail.outbox), 2)

        self.client.force_login(self.customer)
        customer_order_page = self.client.get(reverse('commande_detail', args=[order.reference]))
        self.assertContains(customer_order_page, 'YR-2026-001')
        self.assertContains(customer_order_page, '14 jours après livraison')
        return_response = self.client.post(reverse('demande_retour', args=[order.reference]), {
            'request_type': ReturnRequest.RequestType.EXCHANGE,
            'reason': 'La taille ne convient pas.',
        })
        self.assertRedirects(return_response, reverse('commande_detail', args=[order.reference]))
        return_request = ReturnRequest.objects.get(order=order)
        self.assertEqual(return_request.status, ReturnRequest.Status.PENDING)
        self.assertEqual(return_request.request_type, ReturnRequest.RequestType.EXCHANGE)
        self.assertEqual(len(mail.outbox), 4)
        self.assertIn('Échange', mail.outbox[2].body)
        self.assertEqual(mail.outbox[3].to, [self.customer.email])

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_unpaid_wave_order_cannot_be_marked_shipped(self):
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            payment_method=Order.PaymentMethod.WAVE,
            payment_status=Order.PaymentStatus.PENDING,
            status=Order.Status.AWAITING_PAYMENT,
            subtotal='25000.00',
        )
        self.client.force_login(self.admin)

        response = self.client.post(reverse('admin_expedition', args=[order.reference]), {
            'status': Order.Status.SHIPPED,
            'shipping_carrier': 'Yorwani Express',
            'tracking_number': 'YR-UNPAID',
        })

        self.assertRedirects(response, reverse('admin_commande_detail', args=[order.reference]))
        order.refresh_from_db()
        self.assertEqual(order.status, Order.Status.AWAITING_PAYMENT)
        self.assertFalse(order.tracking_number)
        self.assertEqual(len(mail.outbox), 0)

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ORDER_NOTIFICATION_EMAIL='owner@example.com',
    )
    def test_cash_on_delivery_is_saved_emailed_and_confirmed_by_admin(self):
        mail.outbox.clear()
        self.client.force_login(self.customer)
        session = self.client.session
        session['cart'] = {f'{self.product.pk}:M': {'product_id': self.product.pk, 'quantity': 1, 'size': 'M'}}
        session.save()

        checkout_page = self.client.get(reverse('commande'))
        self.assertContains(checkout_page, 'Wave par lien e-mail')
        self.assertContains(checkout_page, 'Paiement à la livraison')

        response = self.client.post(reverse('commande'), {
            'phone': '0712345678',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': 'cash_on_delivery',
        })
        order = Order.objects.get(user=self.customer)
        self.assertRedirects(response, reverse('commande_detail', args=[order.reference]))
        self.assertEqual(order.payment_method, Order.PaymentMethod.CASH_ON_DELIVERY)
        self.assertEqual(order.payment_status, Order.PaymentStatus.DUE_ON_DELIVERY)
        self.assertEqual(order.status, Order.Status.CONFIRMED)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, [self.customer.email])
        self.assertIn('à régler au livreur', mail.outbox[0].body)
        self.assertIn('5 jours après votre commande', mail.outbox[0].body)
        self.assertIn('http://testserver/', mail.outbox[0].body)
        self.assertIn(f'http://testserver/commande/{order.reference}/', mail.outbox[0].body)
        self.assertIn('http://testserver/compte/commandes/', mail.outbox[0].body)
        self.assertEqual(mail.outbox[1].to, ['owner@example.com'])
        self.assertIn(order.reference, mail.outbox[1].subject)
        self.assertIn(self.customer.email, mail.outbox[1].body)
        self.assertIn('Robe Awa', mail.outbox[1].body)

        customer_order = self.client.get(reverse('commande_detail', args=[order.reference]))
        self.assertContains(customer_order, 'PAIEMENT À LA LIVRAISON')
        self.assertContains(customer_order, 'Rue des Jardins')

        self.client.force_login(self.admin)
        admin_order = self.client.get(reverse('admin_commande_detail', args=[order.reference]))
        self.assertContains(admin_order, 'RÉSIDENCE / LIVRAISON')
        self.assertContains(admin_order, 'Paiement à la livraison')
        confirmation = self.client.post(reverse('admin_paiement_confirmer', args=[order.reference]))
        self.assertRedirects(confirmation, reverse('admin_commande_detail', args=[order.reference]))
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.CONFIRMED)
        self.assertEqual(len(mail.outbox), 3)
        self.assertIn('reçu à la livraison', mail.outbox[2].body)

    def test_login_redirects_owner_to_dashboard_and_customer_to_next(self):
        owner_response = self.client.post(f"{reverse('connexion')}?next=/panier/", {
            'username': self.admin.email,
            'password': 'MotDePasseSolide123!',
        })
        self.assertRedirects(owner_response, reverse('dashboard'))

        self.client.logout()
        customer_response = self.client.post(f"{reverse('connexion')}?next=/collection/", {
            'username': self.customer.email,
            'password': 'MotDePasseSolide123!',
        })
        self.assertRedirects(customer_response, reverse('catalogue'))

    def test_admin_can_authenticate_with_email_when_username_is_different(self):
        response = self.client.post(reverse('connexion'), {
            'username': self.admin.email,
            'password': 'MotDePasseSolide123!',
        })
        self.assertRedirects(response, reverse('dashboard'))

    @override_settings(WAVE_API_KEY='wave_test_key', WAVE_SITE_URL='https://yorwani.example')
    @patch('boutique.wave.urlopen')
    def test_wave_checkout_session_uses_order_amount_and_https_return_urls(self, mock_urlopen):
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            subtotal='25000.00',
        )
        order.refresh_from_db()
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            'id': 'cos-test-checkout',
            'wave_launch_url': 'https://pay.wave.com/c/cos-test-checkout',
        }).encode()
        mock_urlopen.return_value = response

        checkout_session = create_checkout_session(order)

        self.assertEqual(checkout_session['id'], 'cos-test-checkout')
        self.assertEqual(checkout_session['wave_launch_url'], 'https://pay.wave.com/c/cos-test-checkout')
        api_request = mock_urlopen.call_args.args[0]
        payload = json.loads(api_request.data)
        self.assertEqual(payload['amount'], '25000')
        self.assertEqual(payload['currency'], 'XOF')
        self.assertEqual(payload['client_reference'], order.reference)
        self.assertTrue(payload['success_url'].startswith('https://yorwani.example/'))
        self.assertTrue(payload['error_url'].startswith('https://yorwani.example/'))
        self.assertEqual(api_request.get_header('Authorization'), 'Bearer wave_test_key')

    def test_wave_merchant_link_replaces_sample_amount(self):
        link = create_merchant_payment_link(
            'https://pay.wave.com/m/M_ci_zp9lcefif5t-/c/ci/?amount=500',
            '37500.00',
        )

        self.assertEqual(link, 'https://pay.wave.com/m/M_ci_zp9lcefif5t-/c/ci/?amount=37500')

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ORDER_NOTIFICATION_EMAIL='owner@example.com',
        WAVE_API_KEY='',
        WAVE_PAYMENT_LINK_BASE='https://pay.wave.com/m/M_ci_zp9lcefif5t-/c/ci/?amount=500',
    )
    def test_wave_order_uses_merchant_link_with_order_amount(self):
        mail.outbox.clear()
        self.client.force_login(self.customer)
        session = self.client.session
        session['cart'] = {f'{self.product.pk}:M': {'product_id': self.product.pk, 'quantity': 1, 'size': 'M'}}
        session.save()

        response = self.client.post(reverse('commande'), {
            'phone': '0712345678',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': 'wave',
        })

        order = Order.objects.get(user=self.customer)
        expected_link = 'https://pay.wave.com/m/M_ci_zp9lcefif5t-/c/ci/?amount=25000'
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], reverse('commande_detail', args=[order.reference]))
        order.refresh_from_db()
        self.assertEqual(order.wave_launch_url, expected_link)
        self.assertFalse(order.wave_checkout_id)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertIn(expected_link, mail.outbox[0].body)
        self.assertIn('sous 5 jours', mail.outbox[0].body)
        payment_page = self.client.get(reverse('commande_detail', args=[order.reference]))
        self.assertContains(payment_page, 'envoyé par e-mail')
        self.assertNotContains(payment_page, 'Ouvrir Wave et payer')

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ORDER_NOTIFICATION_EMAIL='owner@example.com',
        WAVE_API_KEY='wave_test_key',
        WAVE_SITE_URL='https://yorwani.example',
    )
    @patch('boutique.views.create_checkout_session')
    def test_wave_order_redirects_to_app_and_sends_checkout_link(self, mock_create_session):
        mock_create_session.return_value = {
            'id': 'cos-test-redirect',
            'wave_launch_url': 'https://pay.wave.com/c/cos-test-redirect',
        }
        mail.outbox.clear()
        self.client.force_login(self.customer)
        session = self.client.session
        session['cart'] = {f'{self.product.pk}:M': {'product_id': self.product.pk, 'quantity': 1, 'size': 'M'}}
        session.save()

        response = self.client.post(reverse('commande'), {
            'phone': '0712345678',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': 'wave',
        })

        order = Order.objects.get(user=self.customer)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response['Location'], reverse('commande_detail', args=[order.reference]))
        order.refresh_from_db()
        self.assertEqual(order.wave_checkout_id, 'cos-test-redirect')
        self.assertIn(order.wave_launch_url, mail.outbox[0].body)
        payment_page = self.client.get(reverse('commande_detail', args=[order.reference]))
        self.assertContains(payment_page, 'envoyé par e-mail')
        self.assertNotContains(payment_page, 'Ouvrir Wave et payer')

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        WAVE_WEBHOOK_SECRET='wave_webhook_test_secret',
    )
    def test_signed_wave_webhook_confirms_payment_and_sends_one_email(self):
        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            subtotal='25000.00',
            wave_checkout_id='cos-webhook-test',
        )
        event_body = json.dumps({
            'id': 'event-test',
            'type': 'checkout.session.completed',
            'data': {
                'id': 'cos-webhook-test',
                'amount': '25000',
                'currency': 'XOF',
                'payment_status': 'succeeded',
                'checkout_status': 'complete',
                'transaction_id': 'wave-transaction-test',
            },
        }, separators=(',', ':')).encode()
        timestamp = str(int(time.time()))
        signature = hmac.new(
            b'wave_webhook_test_secret',
            timestamp.encode() + event_body,
            hashlib.sha256,
        ).hexdigest()
        headers = {'HTTP_WAVE_SIGNATURE': f't={timestamp},v1={signature}'}
        mail.outbox.clear()

        invalid_response = self.client.post(
            reverse('wave_webhook'),
            data=event_body,
            content_type='application/json',
            HTTP_WAVE_SIGNATURE=f't={timestamp},v1=invalid',
        )
        self.assertEqual(invalid_response.status_code, 401)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)

        response = self.client.post(reverse('wave_webhook'), data=event_body, content_type='application/json', **headers)
        order.refresh_from_db()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(order.payment_status, Order.PaymentStatus.CONFIRMED)
        self.assertEqual(order.wave_transaction_id, 'wave-transaction-test')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.customer.email])

        duplicate_response = self.client.post(reverse('wave_webhook'), data=event_body, content_type='application/json', **headers)
        self.assertEqual(duplicate_response.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)

    def test_account_name_is_visible_and_logout_shows_gold_confirmation(self):
        self.client.force_login(self.customer)
        account_page = self.client.get(reverse('historique_commandes'))
        self.assertContains(account_page, 'Awa Diallo')
        self.assertContains(account_page, 'boutique/css/account.css')
        self.assertNotContains(account_page, 'header-logout-form')
        self.assertContains(account_page, 'class="signout-button"')

        response = self.client.post(reverse('deconnexion'))
        self.assertRedirects(response, reverse('accueil'), fetch_redirect_response=False)
        home_page = self.client.get(reverse('accueil'))
        self.assertContains(home_page, 'Vous êtes bien déconnecté(e).')
        self.assertContains(home_page, 'message gold success')

    def test_owner_product_form_converts_size_list(self):
        form = ProductForm(data={
            'category': self.category.pk,
            'name': 'Ensemble Naya',
            'description': 'Une coupe nette.',
            'price': '45000',
            'sizes': 'S, M, XL',
            'stock': '5',
        })
        self.assertTrue(form.is_valid(), form.errors)
        product = form.save()
        self.assertEqual(product.sizes, ['S', 'M', 'XL'])
        edit_form = ProductForm(instance=product)
        self.assertEqual(edit_form['sizes'].value(), 'S, M, XL')

    def test_admin_can_hide_and_restore_product_without_deleting_it(self):
        self.client.force_login(self.admin)
        visibility_url = reverse('admin_article_visibilite', args=[self.product.pk])

        hide_response = self.client.post(visibility_url)
        self.assertRedirects(hide_response, reverse('admin_articles'))
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_active)
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(self.client.get(reverse('produit', args=[self.product.slug])).status_code, 404)

        restore_response = self.client.post(visibility_url)
        self.assertRedirects(restore_response, reverse('admin_articles'))
        self.product.refresh_from_db()
        self.assertTrue(self.product.is_active)
        self.assertEqual(self.client.get(reverse('produit', args=[self.product.slug])).status_code, 200)

    def test_product_list_has_one_click_visibility_button_and_keeps_delete_confirmation(self):
        self.client.force_login(self.admin)
        response = self.client.get(reverse('admin_articles'))
        self.assertContains(response, reverse('admin_article_visibilite', args=[self.product.pk]))
        self.assertContains(response, 'class="visibility-toggle"')
        self.assertContains(response, 'Masquer')
        self.assertContains(response, 'confirm(\'Supprimer cet article du catalogue ?\')')

    def test_bulk_product_preview_and_apply_same_description_and_price(self):
        self.client.force_login(self.admin)
        preview = self.client.post(reverse('admin_articles_groupes'), {
            'action': 'preview',
            'product_ids': [str(self.product.pk)],
            'price_mode': 'fixed',
            'price_value': '30000',
            'apply_description': 'on',
            'description_value': 'Description commune.',
            'stock_value': '',
            'target_collection': '',
            'visibility': '',
            'delete_selected': '',
            'confirm_delete': '',
            'next': reverse('admin_articles'),
        })
        self.assertEqual(preview.status_code, 200)
        self.product.refresh_from_db()
        self.assertEqual(str(self.product.price), '25000.00')
        self.assertEqual(self.product.description, 'Une silhouette contemporaine.')

        applied = self.client.post(reverse('admin_articles_groupes'), {
            'action': 'apply',
            'product_ids': [str(self.product.pk)],
            'digest': preview.context['digest'],
            'confirm_delete': '',
            'next': reverse('admin_articles'),
        })
        self.assertRedirects(applied, reverse('admin_articles'), fetch_redirect_response=False)
        self.product.refresh_from_db()
        self.assertEqual(str(self.product.price), '30000.00')
        self.assertEqual(self.product.description, 'Description commune.')
        self.assertTrue(ProductChangeBatch.objects.filter(operation='bulk-update').exists())

    def test_bulk_product_apply_accepts_preview_selection_in_a_different_order(self):
        second = Product.objects.create(
            category=self.category,
            name='Robe Zélie',
            description='Une seconde robe.',
            price='18000.00',
            stock=2,
        )
        self.client.force_login(self.admin)
        preview = self.client.post(reverse('admin_articles_groupes'), {
            'action': 'preview',
            'product_ids': [str(second.pk), str(self.product.pk)],
            'price_mode': 'fixed',
            'price_value': '22000',
            'apply_description': '',
            'description_value': '',
            'stock_value': '',
            'target_collection': '',
            'visibility': '',
            'delete_selected': '',
            'confirm_delete': '',
            'next': reverse('admin_articles'),
        })
        self.assertEqual(preview.status_code, 200)

        applied = self.client.post(reverse('admin_articles_groupes'), {
            'action': 'apply',
            'product_ids': [str(self.product.pk), str(second.pk)],
            'digest': preview.context['digest'],
            'confirm_delete': '',
            'next': reverse('admin_articles'),
        })
        self.assertRedirects(applied, reverse('admin_articles'), fetch_redirect_response=False)
        self.product.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(str(self.product.price), '22000.00')
        self.assertEqual(str(second.price), '22000.00')

    def test_bulk_product_delete_requires_explicit_preview_confirmation(self):
        self.client.force_login(self.admin)
        preview = self.client.post(reverse('admin_articles_groupes'), {
            'action': 'preview',
            'product_ids': [str(self.product.pk)],
            'price_mode': '',
            'price_value': '',
            'stock_value': '',
            'description_value': '',
            'target_collection': '',
            'visibility': '',
            'delete_selected': 'on',
            'confirm_delete': 'yes',
            'next': reverse('admin_articles'),
        })
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, 'SUPPRESSION')
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())

    def test_customer_cannot_toggle_product_visibility(self):
        self.client.force_login(self.customer)
        response = self.client.post(reverse('admin_article_visibilite', args=[self.product.pk]))
        self.assertEqual(response.status_code, 302)
        self.product.refresh_from_db()
        self.assertTrue(self.product.is_active)

    def test_registration_requires_and_saves_a_ten_digit_phone(self):
        registration_page = self.client.get(reverse('inscription'))
        self.assertContains(registration_page, 'name="phone"')
        self.assertContains(registration_page, 'inputmode="numeric"')
        self.assertContains(registration_page, 'pattern="[0-9]{10}"')
        self.assertContains(registration_page, 'maxlength="10"')

        form_data = {
            'first_name': 'Mariam',
            'last_name': 'Kone',
            'email': 'mariam@example.com',
            'phone': '0712345678',
            'password1': 'YorwaniSecurePassword2026!',
            'password2': 'YorwaniSecurePassword2026!',
        }
        form = RegistrationForm(data=form_data)
        self.assertTrue(form.is_valid(), form.errors)
        user = form.save()
        self.assertEqual(user.phone, '0712345678')

        for invalid_phone in ('071234567', 'abcdefghij'):
            with self.subTest(phone=invalid_phone):
                form_data['email'] = f'{invalid_phone}@example.com'
                form_data['phone'] = invalid_phone
                self.assertFalse(RegistrationForm(data=form_data).is_valid())

    def test_catalogue_filters_can_be_combined(self):
        response = self.client.get(reverse('catalogue'), {
            'categorie': self.category.slug,
            'taille': 'M',
            'q': 'Robe',
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Robe Awa')

    def test_catalogue_search_filters_color_price_stock_and_sort(self):
        self.product.material = 'Coton biologique'
        self.product.color = 'Noir'
        self.product.save(update_fields=['material', 'color'])
        red_product = Product.objects.create(
            category=self.category,
            name='Pantalon Naya',
            description='Coupe fluide.',
            material='Lin',
            color='Rouge',
            price='10000.00',
            sizes=['M'],
            stock=0,
        )

        response = self.client.get(reverse('catalogue'), {
            'q': 'coton',
            'couleur': 'Noir',
            'prix_min': '20000',
            'prix_max': '30000',
            'disponible': '1',
            'tri': 'price_asc',
        })

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Robe Awa')
        self.assertNotContains(response, red_product.name)

    def test_customer_can_save_and_remove_favorites(self):
        self.client.force_login(self.customer)
        response = self.client.post(reverse('favori_basculer', args=[self.product.pk]), {'next': reverse('catalogue')})
        self.assertRedirects(response, reverse('catalogue'))
        self.assertTrue(Favorite.objects.filter(user=self.customer, product=self.product).exists())
        favorites_page = self.client.get(reverse('favoris'))
        self.assertContains(favorites_page, self.product.name)
        self.assertContains(favorites_page, 'Retirer des favoris')

        self.client.post(reverse('favori_basculer', args=[self.product.pk]), {'next': reverse('catalogue')})
        self.assertFalse(Favorite.objects.filter(user=self.customer, product=self.product).exists())

    def test_only_previous_buyers_can_post_verified_product_reviews(self):
        self.client.force_login(self.customer)
        review_url = reverse('avis_ajouter', args=[self.product.slug])
        denied_response = self.client.post(review_url, {'rating': '5', 'comment': 'Très belle pièce.'})
        self.assertRedirects(denied_response, reverse('produit', args=[self.product.slug]))
        self.assertFalse(Review.objects.filter(user=self.customer, product=self.product).exists())

        order = Order.objects.create(
            user=self.customer,
            customer_name='Awa Diallo',
            customer_email=self.customer.email,
            phone='0712345678',
            address='Rue des Jardins',
            city='Cocody, Abidjan',
            payment_status=Order.PaymentStatus.CONFIRMED,
            subtotal='25000.00',
        )
        OrderItem.objects.create(order=order, product=self.product, product_name=self.product.name, quantity=1, unit_price=self.product.price)
        self.client.post(review_url, {'rating': '5', 'comment': 'Très belle pièce.'})
        product_page = self.client.get(reverse('produit', args=[self.product.slug]))
        self.assertContains(product_page, 'Très belle pièce.')
        self.assertContains(product_page, 'Achat vérifié')
        self.assertEqual(product_page.context['review_average'], Decimal('5'))

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ORDER_NOTIFICATION_EMAIL='owner@example.com',
        WAVE_PAYMENT_LINK_BASE='',
    )
    def test_coupon_is_applied_to_order_and_usage_counted_once(self):
        coupon = Coupon.objects.create(
            code='yorwani10',
            discount_type=Coupon.DiscountType.PERCENT,
            discount_value='10',
            starts_at=timezone.now() - timedelta(days=1),
            maximum_uses=1,
        )
        self.client.force_login(self.customer)
        session = self.client.session
        session['cart'] = {f'{self.product.pk}:M': {'product_id': self.product.pk, 'quantity': 1, 'size': 'M'}}
        session.save()

        applied = self.client.post(reverse('code_promo_appliquer'), {'coupon_code': 'yorwani10'})
        self.assertRedirects(applied, reverse('panier'))
        self.assertContains(self.client.get(reverse('panier')), '22500 FCFA')
        response = self.client.post(reverse('commande'), {
            'phone': '0712345678',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': Order.PaymentMethod.WAVE,
        })
        self.assertEqual(response.status_code, 302)
        order = Order.objects.get(user=self.customer)
        self.assertEqual(order.subtotal, Decimal('25000.00'))
        self.assertEqual(order.discount_amount, Decimal('2500.00'))
        self.assertEqual(order.total, Decimal('22500.00'))
        self.assertEqual(order.coupon, coupon)
        coupon.refresh_from_db()
        self.assertEqual(coupon.uses_count, 1)

        session = self.client.session
        session['cart'] = {f'{self.product.pk}:M': {'product_id': self.product.pk, 'quantity': 1, 'size': 'M'}}
        session['coupon_code'] = coupon.code
        session.save()
        self.client.post(reverse('commande'), {
            'phone': '0712345678',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': Order.PaymentMethod.WAVE,
        })
        self.assertEqual(Order.objects.filter(user=self.customer).count(), 1)

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ORDER_NOTIFICATION_EMAIL='owner@example.com',
        WAVE_PAYMENT_LINK_BASE='',
    )
    def test_loyalty_points_are_redeemed_earned_at_delivery_and_restored_on_refund(self):
        self.customer.loyalty_points = 100
        self.customer.save(update_fields=['loyalty_points'])
        self.client.force_login(self.customer)
        session = self.client.session
        session['cart'] = {f'{self.product.pk}:M': {'product_id': self.product.pk, 'quantity': 1, 'size': 'M'}}
        session.save()

        response = self.client.post(reverse('commande'), {
            'phone': '0712345678',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': Order.PaymentMethod.CASH_ON_DELIVERY,
            'use_loyalty_points': '1',
        })
        order = Order.objects.get(user=self.customer)
        self.customer.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(order.loyalty_points_used, 100)
        self.assertEqual(order.discount_amount, Decimal('1000.00'))
        self.assertEqual(order.total, Decimal('24000.00'))
        self.assertEqual(self.customer.loyalty_points, 0)

        self.client.force_login(self.admin)
        self.client.post(reverse('admin_paiement_confirmer', args=[order.reference]))
        self.client.post(reverse('admin_expedition', args=[order.reference]), {
            'status': Order.Status.DELIVERED,
            'shipping_carrier': 'Yorwani Express',
            'tracking_number': 'YR-LOYALTY',
        })
        order.refresh_from_db()
        self.customer.refresh_from_db()
        self.assertEqual(order.loyalty_points_awarded, 24)
        self.assertEqual(self.customer.loyalty_points, 24)

        return_request = ReturnRequest.objects.create(
            order=order,
            request_type=ReturnRequest.RequestType.RETURN,
            reason='Article retourné.',
        )
        from django.contrib.admin.sites import AdminSite
        from django.test import RequestFactory
        from .admin import ReturnRequestAdmin

        admin_request = RequestFactory().post('/admin/')
        admin_request.user = self.admin
        return_request.status = ReturnRequest.Status.REFUNDED
        ReturnRequestAdmin(ReturnRequest, AdminSite()).save_model(admin_request, return_request, None, True)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.loyalty_points, 100)

    def test_customer_cannot_open_private_dashboard(self):
        self.client.force_login(self.customer)
        response = self.client.get(reverse('dashboard'))
        self.assertEqual(response.status_code, 302)

    def test_staff_without_superuser_cannot_open_django_admin(self):
        self.customer.is_staff = True
        self.customer.save(update_fields=['is_staff'])
        self.client.force_login(self.customer)
        response = self.client.get('/admin/')
        self.assertEqual(response.status_code, 302)

    def test_visitor_must_sign_in_to_checkout(self):
        session = self.client.session
        session['cart'] = {f'{self.product.pk}:M': {'product_id': self.product.pk, 'quantity': 1, 'size': 'M'}}
        session.save()
        response = self.client.get(reverse('commande'))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('connexion'), response.url)

    @override_settings(
        EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
        ORDER_NOTIFICATION_EMAIL='owner@example.com',
        WAVE_PAYMENT_LINK_BASE='',
    )
    def test_order_reserves_stock_and_requires_admin_payment_confirmation(self):
        mail.outbox.clear()
        self.client.force_login(self.customer)
        session = self.client.session
        session['cart'] = {f'{self.product.pk}:M': {'product_id': self.product.pk, 'quantity': 2, 'size': 'M'}}
        session.save()
        response = self.client.post(reverse('commande'), {
            'phone': '+2250700000000',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': 'wave',
        })
        order = Order.objects.get(user=self.customer)
        self.assertRedirects(response, reverse('commande_detail', args=[order.reference]))
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 2)
        self.assertEqual(order.subtotal, 50000)
        self.assertEqual(order.payment_status, Order.PaymentStatus.PENDING)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(mail.outbox[0].to, [self.customer.email])
        self.assertIn(order.reference, mail.outbox[0].body)
        self.assertIn('5 jours', mail.outbox[0].body)
        self.assertIn('Le lien de paiement Wave vous sera envoyé par e-mail', mail.outbox[0].body)
        self.assertIn(f'http://testserver/commande/{order.reference}/', mail.outbox[0].body)
        self.assertIn('http://testserver/compte/commandes/', mail.outbox[0].body)
        self.assertEqual(mail.outbox[1].to, ['owner@example.com'])
        self.assertIn(order.reference, mail.outbox[1].subject)
        self.assertIn(self.customer.email, mail.outbox[1].body)
        self.assertIn(f'http://testserver/maison/commandes/{order.reference}/', mail.outbox[1].body)
        self.assertNotIn('/maison/commandes/', mail.outbox[0].body)

        order_page = self.client.get(reverse('commande_detail', args=[order.reference]))
        self.assertContains(order_page, 'votre commande sera expédiée sous 5 jours')
        receipt_response = self.client.get(reverse('recu', args=[order.reference]))
        self.assertEqual(receipt_response.status_code, 409)

        self.client.force_login(self.admin)
        confirmation = self.client.post(reverse('admin_paiement_confirmer', args=[order.reference]))
        self.assertRedirects(confirmation, reverse('admin_commande_detail', args=[order.reference]))
        self.assertEqual(len(mail.outbox), 3)
        self.assertIn('Paiement confirmé', mail.outbox[2].subject)
        self.assertIn('commande Yorwani est maintenant confirmée', mail.outbox[2].body)
        self.assertIn('5 jours', mail.outbox[2].body)
        order.refresh_from_db()
        self.assertEqual(order.payment_status, Order.PaymentStatus.CONFIRMED)
        receipt_response = self.client.get(reverse('recu', args=[order.reference]))
        self.assertEqual(receipt_response.status_code, 200)

    def test_checkout_rejects_combined_sizes_over_available_stock(self):
        self.client.force_login(self.customer)
        session = self.client.session
        session['cart'] = {
            f'{self.product.pk}:S': {'product_id': self.product.pk, 'quantity': 3, 'size': 'S'},
            f'{self.product.pk}:M': {'product_id': self.product.pk, 'quantity': 2, 'size': 'M'},
        }
        session.save()
        response = self.client.post(reverse('commande'), {
            'phone': '+2250700000000',
            'address': 'Rue des Jardins',
            'city': 'Cocody, Abidjan',
            'payment_method': 'wave',
        })
        self.assertRedirects(response, reverse('panier'))
        self.assertFalse(Order.objects.filter(user=self.customer).exists())
        self.product.refresh_from_db()
        self.assertEqual(self.product.stock, 4)
