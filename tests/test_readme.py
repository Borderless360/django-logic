"""Run the shop example in a separate Django project with its own app registry."""
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


class ReadmeTests(unittest.TestCase):
    def test_order_fulfilment(self):
        root = Path(__file__).resolve().parents[1]
        readme = (root / 'README.md').read_text()
        with tempfile.TemporaryDirectory() as directory:
            shop = Path(directory) / 'shop'
            shop.mkdir()
            (shop / '__init__.py').touch()
            for name in ('models.py', 'process.py', 'apps.py', 'tests.py', 'settings_test.py'):
                blocks = re.findall(r'^```python\n# ' + re.escape(name) + r'\n(.*?)^```', readme, re.M | re.S)
                self.assertEqual(len(blocks), 1, name)
                (shop / name).write_text(blocks[0])

            with (shop / 'settings_test.py').open('a') as settings:
                settings.write("""
SECRET_KEY = 'readme-test'
INSTALLED_APPS = ['django.contrib.auth', 'django.contrib.contenttypes', 'django_logic', 'shop']
DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}
""")
            result = subprocess.run(
                [sys.executable, '-m', 'django', 'test', 'shop', '--verbosity=2'],
                cwd=directory,
                env={**os.environ, 'PYTHONPATH': str(root), 'DJANGO_SETTINGS_MODULE': 'shop.settings_test'},
                capture_output=True, text=True, timeout=60,
            )
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertIn('test_happy_path', output)
            self.assertIn('test_courier_failure_is_recorded', output)
