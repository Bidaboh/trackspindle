import os
from pathlib import Path
from urllib.parse import urlsplit, unquote
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent
SECRET_KEY = os.environ.get('SECRET_KEY', '')
if not SECRET_KEY:
    raise ImproperlyConfigured('SECRET_KEY must be set.')
DEBUG = False
# Django logs the converted response once, including exc_info for uncaught errors.
# Keep the original request record away from parent handlers and formatters.
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {
        'request_error': {'class': 'music_manager.native.request_errors.RequestErrorHandler'},
    },
    'loggers': {
        'django.request': {'handlers': ['request_error'], 'level': 'ERROR', 'propagate': False},
    },
}
ALLOWED_HOSTS = list(dict.fromkeys(['localhost','127.0.0.1',*[v.strip() for v in os.environ.get('ALLOWED_HOSTS','').split(',') if v.strip()]]))
CSRF_TRUSTED_ORIGINS = [v.strip() for v in os.environ.get('CSRF_TRUSTED_ORIGINS','').split(',') if v.strip()]
try:
    POOL_MAX_SIZE=int(os.environ.get('DATABASE_POOL_MAX_SIZE','8'))
    HTTP_PORT=int(os.environ.get('HTTP_PORT','8095'))
    if POOL_MAX_SIZE<1 or not 1<=HTTP_PORT<=65535:raise ValueError()
except ValueError:
    raise ImproperlyConfigured('DATABASE_POOL_MAX_SIZE must be positive and HTTP_PORT must be 1–65535') from None
url = urlsplit(os.environ.get('DATABASE_URL', ''))
if url.scheme not in ('postgres', 'postgresql') or not url.hostname or not url.username or not url.path.strip('/') or url.query or url.fragment:
    raise ImproperlyConfigured('DATABASE_URL must be a PostgreSQL URL with host, user and database (no query options).')
DATABASES = {'default': {'ENGINE': 'django.db.backends.postgresql', 'NAME': unquote(url.path[1:]),
    'USER': unquote(url.username), 'PASSWORD': unquote(url.password or ''), 'HOST': url.hostname,
    'PORT': url.port or 5432, 'CONN_MAX_AGE': 0,
    'OPTIONS': {'pool': {'min_size': 0, 'max_size': POOL_MAX_SIZE, 'timeout': 30}, 'connect_timeout': 10}}}
# Register PostgreSQL index expression wrappers (including OpClass) before migrations.
INSTALLED_APPS = ['django.contrib.auth', 'django.contrib.contenttypes', 'django.contrib.sessions',
                  'django.contrib.staticfiles', 'django.contrib.postgres', 'music_manager.native']
MIDDLEWARE = ['django.middleware.security.SecurityMiddleware', 'whitenoise.middleware.WhiteNoiseMiddleware',
              'django.contrib.sessions.middleware.SessionMiddleware', 'django.middleware.common.CommonMiddleware',
              'music_manager.native.backup_upload.BackupUploadCsrfMiddleware', 'django.contrib.auth.middleware.AuthenticationMiddleware',
              'django.middleware.clickjacking.XFrameOptionsMiddleware', 'music_manager.native.views.display_timezone', 'music_manager.native.confirmations.ConfirmationMiddleware']
ROOT_URLCONF = 'music_manager.urls'
WSGI_APPLICATION = 'music_manager.wsgi.application'
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
TIME_ZONE = 'UTC'
USE_TZ = True
TEMPLATES = [{'BACKEND': 'django.template.backends.django.DjangoTemplates',
              'DIRS': [BASE_DIR / 'templates'], 'APP_DIRS': True,
              'OPTIONS': {'context_processors': ['django.template.context_processors.request',
                                                 'django.contrib.auth.context_processors.auth']}}]
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = '/tmp/music-manager-static'
LOGIN_URL = '/login/'
LOGIN_REDIRECT_URL = '/'
LOGOUT_REDIRECT_URL = '/login/'
SESSION_COOKIE_HTTPONLY = True
secure_cookies=os.environ.get('SECURE_COOKIES','false').lower()
if secure_cookies not in ('true','false'):
    raise ImproperlyConfigured('SECURE_COOKIES must be true or false')
SESSION_COOKIE_SECURE = secure_cookies=='true'
CSRF_COOKIE_SECURE = SESSION_COOKIE_SECURE
AUTH_PASSWORD_VALIDATORS = [{'NAME': 'django.contrib.auth.password_validation.' + name} for name in
    ('MinimumLengthValidator', 'CommonPasswordValidator', 'UserAttributeSimilarityValidator', 'NumericPasswordValidator')]

