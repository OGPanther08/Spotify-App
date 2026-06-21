from django.contrib.auth.models import User
from django.db import models

class Song(models.Model):
    track_id = models.CharField(max_length=255, unique=True, db_index=True)
    track_name = models.CharField(max_length=255, db_index=True)
    artist_names = models.TextField()
    album_art = models.URLField(blank=True, null=True)
    genres = models.TextField(blank=True)
    popularity = models.IntegerField(blank=True, null=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    
    # Many-to-Many relationship with users
    users = models.ManyToManyField(User, related_name="songs")
    
    class Meta:
        indexes = [
            models.Index(fields=['track_name', 'popularity']),
            models.Index(fields=['created_at', 'popularity']),
        ]

    def __str__(self):
        return self.track_name

class SpotifyToken(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    access_token = models.TextField()
    refresh_token = models.TextField()
    token_type = models.CharField(max_length=50)
    expires_at = models.DateTimeField()

class ListeningHistory(models.Model):
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    song = models.ForeignKey(Song, on_delete=models.CASCADE)
    played_at = models.DateTimeField(auto_now_add=True, db_index=True)
    duration_listened = models.PositiveIntegerField(null=True, blank=True)  # in seconds
    
    class Meta:
        indexes = [
            models.Index(fields=['user', 'played_at']),
            models.Index(fields=['song', 'played_at']),
        ]
        ordering = ['-played_at']
    def __str__(self):
        return f"{self.user.username} listened to {self.song.track_name} on {self.timestamp}"
    
class GameLobby(models.Model):
    code = models.CharField(max_length=6, unique=True)
    host = models.ForeignKey(User, on_delete=models.CASCADE)
    playlist_id = models.CharField(max_length=100)
    is_active = models.BooleanField(default=True)

class Player(models.Model):
    lobby = models.ForeignKey(GameLobby, related_name='players', on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    score = models.IntegerField(default=0)

class GameRound(models.Model):
    lobby = models.ForeignKey(GameLobby, on_delete=models.CASCADE)
    track_uri = models.CharField(max_length=100)
    answer_type = models.CharField(choices=[('title', 'Title'), ('artist', 'Artist')], max_length=10)
    mask = models.CharField(max_length=100, default='')
    answer = models.CharField(max_length=100, default='')

class Guess(models.Model):
    player = models.ForeignKey(Player, on_delete=models.CASCADE)
    round = models.ForeignKey(GameRound, on_delete=models.CASCADE)
    text = models.CharField(max_length=100)
    correct = models.BooleanField(default=False)