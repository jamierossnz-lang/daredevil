from allauth.account.decorators import secure_admin_login
from django.contrib import admin
from django.urls import path, include

# Django admin's own login form skips allauth, so it had no failed-login
# limit and no passkey step, and it's reachable from the internet through
# the tunnel. This sends it to allauth's login instead; signed-in users
# who aren't staff get a 403.
admin.site.login = secure_admin_login(admin.site.login)

urlpatterns = [
    path('admin/', admin.site.urls),
    path('accounts/', include('allauth.urls')),
    path('', include('apps.arr.urls')),
    path('', include('apps.media_tracker.urls')),
    path('downloads/', include('apps.downloads.urls')),
    path('qbt/', include('apps.qbt.urls')),
    path('plex/', include('apps.plex.urls')),
    path('notifications/', include('apps.notifications.urls')),
    path('activity/', include('apps.events.urls')),
    path('foryou/', include('apps.discover.urls')),
    path('calendar/', include('apps.calendar.urls')),
]
