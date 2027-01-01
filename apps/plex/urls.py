from django.urls import path
from . import views

app_name = 'plex'

urlpatterns = [
    path('', views.library, name='library'),
    path('thumb/', views.thumb, name='thumb'),
    path('delete/<str:rating_key>/', views.plex_delete, name='delete'),
    path('episodes/<str:rating_key>/', views.plex_episodes, name='episodes'),
    path('ignore/<str:rating_key>/', views.plex_ignore, name='ignore'),

    # Plex → Daredevil (secret-checked, exempt from login — see accounts.middleware)
    path('hook/<str:secret>/', views.webhook, name='webhook'),
    path('settings/webhook/', views.webhook_settings, name='webhook_settings'),
    path('settings/webhook/connect/', views.webhook_connect, name='webhook_connect'),
    path('settings/webhook/disconnect/', views.webhook_disconnect, name='webhook_disconnect'),
]
