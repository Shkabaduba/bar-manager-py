from django.conf import settings
from django.contrib import admin
from django.urls import include, path

from bar.views import BarLoginView

urlpatterns = [
    path("admin/", admin.site.urls),
    path("i18n/", include("django.conf.urls.i18n")),
    path("", include("bar.urls", namespace="bar")),
    path("accounts/login/", BarLoginView.as_view(), name="login"),
    path("accounts/", include("django.contrib.auth.urls")),
]

if settings.DEBUG and "debug_toolbar" in settings.INSTALLED_APPS:
    from debug_toolbar.toolbar import debug_toolbar_urls

    urlpatterns += debug_toolbar_urls()
