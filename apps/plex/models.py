from django.db import models


class PlexIgnored(models.Model):
    """Items the user has dismissed from the cleanup candidates list."""
    rating_key = models.CharField(max_length=50, unique=True)
    title = models.CharField(max_length=500, blank=True)
    ignored_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-ignored_at']

    def __str__(self):
        return f'{self.title} ({self.rating_key})'


class PlexWebhook(models.Model):
    """Singleton — always use PlexWebhook.get(). The secret in the URL Plex
    posts to (apps.plex.views.webhook), which is exempt from the login."""
    secret = models.CharField(max_length=64)

    @classmethod
    def get(cls):
        obj = cls.objects.first()
        if obj is None:
            import secrets
            obj = cls.objects.create(secret=secrets.token_hex(16))
        return obj
