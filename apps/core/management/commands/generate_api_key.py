"""Print a fresh server key for API payload encryption.

    python manage.py generate_api_key

Put the output in the environment as API_CRYPTO_PRIVATE_KEY. Without it the server derives
a key from SECRET_KEY, which is fine for development.
"""

from django.core.management.base import BaseCommand

from apps.core.crypto import generate_private_key_b64


class Command(BaseCommand):
    help = "Generate a P-256 private key (base64 PKCS8) for API_CRYPTO_PRIVATE_KEY."

    def handle(self, *args, **options):
        self.stdout.write(f"API_CRYPTO_PRIVATE_KEY={generate_private_key_b64()}")
