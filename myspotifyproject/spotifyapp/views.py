import random
import spotipy
from spotipy.oauth2 import SpotifyOAuth
from django.shortcuts import render, redirect
from django.http import HttpResponse, JsonResponse
from django.core.paginator import Paginator
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User
from django.views.decorators.http import require_POST
import environ
import os
import requests
import logging
from myspotifyproject.settings import BASE_DIR
from .models import Song, ListeningHistory, GameLobby, SpotifyToken, Player, GameRound
from django.db.models import Count
import time
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.utils import timezone
from datetime import timedelta
from functools import partial

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# Constants
# ─────────────────────────────────────────────
TIMEOUT = 5
MAX_RETRIES = 3
RATE_LIMIT_WINDOW = 3600       # 1 hour
MAX_REQUESTS_PER_WINDOW = 1000

# Valid Spotify time ranges — validated before passing to API
VALID_TIME_RANGES = {'short_term', 'medium_term', 'long_term'}

# ─────────────────────────────────────────────
# Environment
# ─────────────────────────────────────────────
env = environ.Env()
environ.Env.read_env(os.path.join(BASE_DIR, '.env'), overwrite=False)

SPOTIFY_CLIENT_ID     = env('SPOTIPY_CLIENT_ID')
SPOTIFY_CLIENT_SECRET = env('SPOTIPY_CLIENT_SECRET')
SPOTIFY_REDIRECT_URI  = env('SPOTIPY_REDIRECT_URI')  # Set in .env, e.g. https://yourdomain.com/spotify/callback/
SPOTIFY_SCOPE = (
    'user-read-private user-read-email streaming '
    'playlist-modify-private playlist-modify-public '
    'user-library-read user-top-read user-read-recently-played '
    'playlist-read-private user-modify-playback-state '
    'user-read-playback-state'
)

# ─────────────────────────────────────────────
# Connection pooling — shared across requests
# ─────────────────────────────────────────────
_session = requests.Session()
_adapter = requests.adapters.HTTPAdapter(
    max_retries=MAX_RETRIES,
    pool_connections=20,
    pool_maxsize=50,
)
_session.mount('https://', _adapter)
_session.request = partial(_session.request, timeout=(TIMEOUT, TIMEOUT * 2))


def _make_oauth():
    return SpotifyOAuth(
        client_id=SPOTIFY_CLIENT_ID,
        client_secret=SPOTIFY_CLIENT_SECRET,
        redirect_uri=SPOTIFY_REDIRECT_URI,
        scope=SPOTIFY_SCOPE,
    )


# ─────────────────────────────────────────────
# Rate limiting
# ─────────────────────────────────────────────
def check_rate_limit(user_id):
    cache_key = f'rate_limit_{user_id}'
    cache.add(cache_key, 0, RATE_LIMIT_WINDOW)
    count = cache.incr(cache_key)
    return count <= MAX_REQUESTS_PER_WINDOW


# ─────────────────────────────────────────────
# Spotify OAuth flow
# ─────────────────────────────────────────────
def spotify_login(request):
    logger.info("Spotify login requested.")
    sp_oauth = _make_oauth()
    auth_url = sp_oauth.get_authorize_url()
    return redirect(auth_url)


def spotify_callback(request):
    code = request.GET.get('code')
    if not code:
        return redirect('login_view')

    sp_oauth = _make_oauth()
    token_info = sp_oauth.get_access_token(code, as_dict=True)
    if not token_info or 'access_token' not in token_info:
        return redirect('login_view')

    expires_at = timezone.now() + timedelta(seconds=token_info['expires_in'])

    sp = spotipy.Spotify(auth=token_info['access_token'], requests_session=_session)
    spotify_profile = sp.current_user()
    spotify_user_id = spotify_profile['id']

    user, _ = User.objects.get_or_create(
        username=spotify_user_id,
        defaults={'email': spotify_profile.get('email', '')},
    )

    if request.user.is_authenticated and request.user != user:
        logout(request)

    login(request, user)

    SpotifyToken.objects.update_or_create(
        user=user,
        defaults={
            'access_token': token_info['access_token'],
            'refresh_token': token_info['refresh_token'],
            'token_type': token_info['token_type'],
            'expires_at': expires_at,
        },
    )
    # Invalidate any stale token cache
    cache.delete(f'spotify_token_{user.id}')
    return redirect('view_top_artists')


# ─────────────────────────────────────────────
# Spotify client helper (with token refresh)
# ─────────────────────────────────────────────
def get_spotify_client(request):
    if not request.user.is_authenticated:
        return None

    user = request.user
    cache_key = f'spotify_token_data_{user.id}'

    # Cache token data as a plain dict — not a model instance
    token_data = cache.get(cache_key)

    if token_data is None:
        token_obj = SpotifyToken.objects.filter(user=user).first()
        if not token_obj:
            return None
        token_data = {
            'access_token': token_obj.access_token,
            'refresh_token': token_obj.refresh_token,
            'expires_at': token_obj.expires_at,
        }
        cache.set(cache_key, token_data, timeout=60)  # short TTL — we'll refresh as needed

    # Refresh if expiring within 5 minutes
    if token_data['expires_at'] <= timezone.now() + timedelta(minutes=5):
        lock_key = f'token_refresh_lock_{user.id}'
        if not cache.get(lock_key):
            cache.set(lock_key, True, timeout=30)
            try:
                sp_oauth = _make_oauth()
                refreshed = sp_oauth.refresh_access_token(token_data['refresh_token'])
                new_expires_at = timezone.now() + timedelta(seconds=refreshed['expires_in'])

                # Update DB
                SpotifyToken.objects.filter(user=user).update(
                    access_token=refreshed['access_token'],
                    expires_at=new_expires_at,
                )

                # Update cache
                token_data = {
                    'access_token': refreshed['access_token'],
                    'refresh_token': token_data['refresh_token'],
                    'expires_at': new_expires_at,
                }
                cache.set(cache_key, token_data, timeout=60)
            except Exception as e:
                logger.error(f"Failed to refresh token for user {user.username}: {e}")
                cache.delete(cache_key)
                return None
            finally:
                cache.delete(lock_key)

    return spotipy.Spotify(auth=token_data['access_token'], requests_session=_session)


# ─────────────────────────────────────────────
# Auth views
# ─────────────────────────────────────────────
def login_view(request):
    """Standard username/password login — CSRF protection fully enabled."""
    if request.method == 'POST':
        username = request.POST.get('username', '').strip()
        password = request.POST.get('password', '')
        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            return redirect('index')
        return render(request, 'spotifyapp/login.html', {'error': 'Invalid username or password.'})
    return render(request, 'spotifyapp/login.html')


def logout_view(request):
    logout(request)
    return redirect('login_view')


def register_view(request):
    if request.method == 'POST':
        form = UserCreationForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect('login_view')
    else:
        form = UserCreationForm()
    return render(request, 'spotifyapp/register.html', {'form': form})


# ─────────────────────────────────────────────
# Spotify debug/test endpoint (admin only)
# ─────────────────────────────────────────────
@login_required
def test_spotify_connection(request):
    if not request.user.is_staff:
        return HttpResponse('Forbidden', status=403)
    sp = get_spotify_client(request)
    if not sp:
        return redirect('spotify_login')
    try:
        return JsonResponse(sp.current_user())
    except spotipy.exceptions.SpotifyException as e:
        logger.error(f"Error connecting to Spotify API: {e}")
        return HttpResponse(f"Error: {e}", status=500)


# ─────────────────────────────────────────────
# Song helpers
# ─────────────────────────────────────────────
def extract_playlist_id(playlist_link):
    try:
        playlist_id = playlist_link.split('/')[-1].split('?')[0]
        if not playlist_id:
            raise ValueError("Empty playlist ID.")
        return playlist_id
    except Exception as e:
        logger.error(f"Error extracting playlist ID: {e}")
        return None


@login_required
def get_or_create_song(request, track):
    """
    Get or create a Song record.
    NOTE: Genres are fetched lazily and only for new songs to reduce API calls.
    For bulk imports use add_all_songs_to_database which batches artist lookups.
    """
    user = request.user
    try:
        track_id = track.get('id')
        if not track_id:
            return None

        song, created = Song.objects.get_or_create(track_id=track_id)

        if created:
            song.track_name = track.get('name', 'Unknown')
            song.artist_names = ', '.join(
                a.get('name', 'Unknown') for a in track.get('artists', [])
            )
            images = track.get('album', {}).get('images', [])
            song.album_art = images[0]['url'] if images else ''
            song.popularity = track.get('popularity', 0)

            # Fetch genres for all artists in a single batched call
            artist_ids = [a['id'] for a in track.get('artists', []) if a.get('id')]
            genres = []
            if artist_ids:
                try:
                    sp = get_spotify_client(request)
                    if sp:
                        artists_data = sp.artists(artist_ids[:50])
                        for artist_info in artists_data.get('artists', []):
                            if artist_info:
                                genres.extend(artist_info.get('genres', []))
                except Exception as e:
                    logger.warning(f"Failed to fetch genres: {e}")

            song.genres = ', '.join(set(genres))
            song.save()

        if not song.users.filter(id=user.id).exists():
            song.users.add(user)

        return song
    except Exception as e:
        logger.error(f"Error in get_or_create_song: {e}")
        return None


# ─────────────────────────────────────────────
# Views
# ─────────────────────────────────────────────
@login_required
def index(request):
    album_art_urls = list(
        Song.objects.filter(users=request.user)
        .exclude(album_art='')
        .exclude(album_art__isnull=True)
        .values_list('album_art', flat=True)[:200]
    )
    random.shuffle(album_art_urls)
    return render(request, 'spotifyapp/index.html', {
        'album_art_urls': album_art_urls[:50],
    })


@login_required
def view_top_artists(request, time_range='short_term'):
    if time_range not in VALID_TIME_RANGES:
        time_range = 'short_term'

    sp = get_spotify_client(request)
    if not sp:
        return redirect('spotify_login')

    try:
        top_artists = sp.current_user_top_artists(limit=50, time_range=time_range)['items']
        artists = [
            {
                'rank': i + 1,
                'name': a.get('name', 'Unknown'),
                'photo': a['images'][0]['url'] if a.get('images') else '',
                'popularity': a.get('popularity', 0),
            }
            for i, a in enumerate(top_artists)
        ]
        return render(request, 'spotifyapp/view_top_artists.html', {
            'artists': artists,
            'time_range': time_range,
        })
    except Exception as e:
        logger.error(f"Error in view_top_artists: {e}")
        return render(request, 'spotifyapp/view_top_artists.html', {'artists': [], 'time_range': time_range})


@login_required
def view_top_songs(request, time_range='short_term'):
    if time_range not in VALID_TIME_RANGES:
        time_range = 'short_term'

    sp = get_spotify_client(request)
    if not sp:
        return redirect('spotify_login')

    try:
        top_tracks = sp.current_user_top_tracks(limit=50, time_range=time_range).get('items', [])
        songs = []
        for i, track in enumerate(top_tracks):
            song = get_or_create_song(request, track)
            if song:
                songs.append({
                    'index': i + 1,
                    'track_name': song.track_name,
                    'artist_names': song.artist_names,
                    'album_art': song.album_art,
                    'popularity': song.popularity,
                })
        return render(request, 'spotifyapp/view_top_songs.html', {
            'songs': songs,
            'time_range': time_range,
        })
    except Exception as e:
        logger.error(f"Error in view_top_songs: {e}")
        return render(request, 'spotifyapp/view_top_songs.html', {'songs': [], 'time_range': time_range})


@login_required
def view_last_50_listens(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect('spotify_login')

    try:
        user = request.user
        recent_items = sp.current_user_recently_played(limit=50).get('items', [])

        songs = []
        history_to_create = []

        for i, item in enumerate(recent_items):
            track = item.get('track')
            if not track:
                continue
            song = get_or_create_song(request, track)
            if song:
                history_to_create.append(ListeningHistory(user=user, song=song))
                songs.append({
                    'index': i + 1,
                    'track_name': song.track_name,
                    'artist_names': song.artist_names,
                    'album_art': song.album_art,
                    'popularity': song.popularity,
                })

        # Bulk create listening history in one DB write
        ListeningHistory.objects.bulk_create(history_to_create, ignore_conflicts=True)

        return render(request, 'spotifyapp/view_last_50_songs.html', {
            'songs': songs,
            'time_range': 'Recent Listens',
        })
    except Exception as e:
        logger.error(f"Error in view_last_50_listens: {e}")
        return render(request, 'spotifyapp/view_last_50_songs.html', {'songs': []})


@login_required
def view_top_genres(request):
    user = request.user
    page_number = request.GET.get('page', 1)
    sp = get_spotify_client(request)
    if not sp:
        return redirect('spotify_login')

    cache_key = f'user_top_genres_{user.id}'
    genre_list = cache.get(cache_key)

    if genre_list is None:
        # Single DB query — get all genre data at once
        user_songs = list(
            Song.objects.filter(users=user)
            .exclude(genres='')
            .values('track_id', 'genres', 'album_art', 'artist_names', 'popularity')
        )

        # Count genres
        genre_counts = {}
        for song in user_songs:
            for g in song['genres'].split(','):
                g = g.strip()
                if g:
                    genre_counts[g] = genre_counts.get(g, 0) + 1

        sorted_genres = sorted(genre_counts.items(), key=lambda x: x[1], reverse=True)

        # Build a lookup: genre -> list of (album_art, artist) sorted by popularity
        genre_art = {}
        for song in sorted(user_songs, key=lambda s: s['popularity'] or 0, reverse=True):
            art = (song['album_art'] or '').strip()
            artist = song['artist_names'].split(',')[0].strip()
            if not art:
                continue
            for g in song['genres'].split(','):
                g = g.strip()
                if g and g in genre_counts:
                    if g not in genre_art:
                        genre_art[g] = []
                    if len(genre_art[g]) < 4:
                        # Avoid duplicate artists/art
                        existing_arts = {x[0] for x in genre_art[g]}
                        existing_artists = {x[1] for x in genre_art[g]}
                        if art not in existing_arts and artist not in existing_artists:
                            genre_art[g].append((art, artist))

        genre_list = []
        placeholder = 'https://via.placeholder.com/150?text=No+Image'
        for rank, (genre, count) in enumerate(sorted_genres, start=1):
            pairs = genre_art.get(genre, [])
            # Pad with placeholders if fewer than 4
            while len(pairs) < 4:
                pairs.append((placeholder, 'Unknown'))
            images = [p[0] for p in pairs[:4]]
            artists = [p[1] for p in pairs[:4]]
            genre_list.append((rank, genre, count, images, artists))

        cache.set(cache_key, genre_list, 60 * 60)

    paginator = Paginator(genre_list, 50)
    page_obj = paginator.get_page(page_number)
    return render(request, 'spotifyapp/view_top_genres.html', {'genres': page_obj})


@login_required
def add_all_songs_to_database(request):
    """
    Import all saved tracks from Spotify into the local DB.
    Batches artist lookups (50 at a time) to minimize API calls.
    """
    sp = get_spotify_client(request)
    if not sp:
        return redirect('spotify_login')

    user = request.user
    existing_ids = set(
        Song.objects.filter(users=user).values_list('track_id', flat=True)
    )

    songs_added = 0
    try:
        results = sp.current_user_saved_tracks(limit=50)
        while results:
            page_tracks = []
            artist_ids_needed = []

            for item in results['items']:
                track = item.get('track')
                if not track or not track.get('id') or track['id'] in existing_ids:
                    continue
                page_tracks.append(track)
                for artist in track.get('artists', []):
                    if artist.get('id'):
                        artist_ids_needed.append(artist['id'])

            # Batch-fetch artist genres (deduplicated, 50 at a time)
            artist_genres = {}
            unique_artist_ids = list(set(artist_ids_needed))
            for i in range(0, len(unique_artist_ids), 50):
                chunk = unique_artist_ids[i:i + 50]
                try:
                    artists_data = sp.artists(chunk)
                    for a in artists_data.get('artists', []):
                        if a:
                            artist_genres[a['id']] = a.get('genres', [])
                except Exception as e:
                    logger.warning(f"Failed to fetch artists batch: {e}")

            # Build Song objects
            songs_to_create = []
            for track in page_tracks:
                genre_set = set()
                for artist in track.get('artists', []):
                    genre_set.update(artist_genres.get(artist.get('id', ''), []))

                images = track.get('album', {}).get('images', [])
                songs_to_create.append(Song(
                    track_id=track['id'],
                    track_name=track.get('name', 'Unknown'),
                    artist_names=', '.join(a.get('name', '') for a in track.get('artists', [])),
                    album_art=images[0]['url'] if images else '',
                    popularity=track.get('popularity', 0),
                    genres=', '.join(genre_set),
                ))

            # Bulk create, skip duplicates
            created = Song.objects.bulk_create(songs_to_create, ignore_conflicts=True)
            songs_added += len(songs_to_create)

            # Add user relationships (bulk)
            new_track_ids = [s.track_id for s in songs_to_create]
            new_songs = Song.objects.filter(track_id__in=new_track_ids)
            for song in new_songs:
                song.users.add(user)
                existing_ids.add(song.track_id)

            results = sp.next(results) if results['next'] else None

        return HttpResponse(f"Added {songs_added} songs to the database.")
    except Exception as e:
        logger.error(f"Error adding songs to database: {e}")
        return HttpResponse("Failed to add songs to the database.", status=500)


@login_required
def get_recently_played_tracks(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect('spotify_login')
    try:
        results = sp.current_user_recently_played(limit=50)
        tracks = results['items']
        while results.get('next'):
            results = sp.next(results)
            tracks.extend(results['items'])
        for item in tracks:
            track = item.get('track')
            if track:
                get_or_create_song(request, track)
        return tracks
    except Exception as e:
        logger.error(f"Error fetching recently played: {e}")
        return []


def get_all_user_tracks(request):
    """Returns a list of all track IDs in the user's playlists + liked songs."""
    sp = get_spotify_client(request)
    if not sp:
        return []
    user_tracks = []
    playlists = sp.current_user_playlists()
    for playlist in playlists['items']:
        results = sp.playlist_tracks(playlist['id'])
        for item in results['items']:
            track = item.get('track')
            if track and track.get('id') and not track.get('is_local'):
                user_tracks.append(track['id'])
    results = sp.current_user_saved_tracks(limit=50)
    while results:
        for item in results['items']:
            track = item['track']
            if track and track.get('id') and not track.get('is_local'):
                user_tracks.append(track['id'])
        results = sp.next(results) if results.get('next') else None
    return user_tracks


def create_playlist(request, name):
    sp = get_spotify_client(request)
    if not sp:
        return None
    try:
        playlist = sp.user_playlist_create(sp.current_user()['id'], name, public=False)
        return playlist['id']
    except Exception as e:
        logger.error(f"Error creating playlist: {e}")
        return None


def add_tracks_to_playlist(request, playlist_id, track_ids):
    sp = get_spotify_client(request)
    if not sp:
        return
    try:
        # Spotify max 100 tracks per call
        for i in range(0, len(track_ids), 100):
            sp.playlist_add_items(playlist_id, track_ids[i:i + 100])
    except Exception as e:
        logger.error(f"Error adding tracks to playlist: {e}")


@login_required
def create_genre_playlist(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect('spotify_login')

    if request.method == 'POST':
        genre = request.POST.get('explore_a_genre', '').strip()
        if not genre:
            return HttpResponse("Genre is required.", status=400)

        try:
            num_songs = max(1, min(int(request.POST.get('num_songs', 50)), 200))
        except ValueError:
            num_songs = 50

        genre_tracks = []
        offset = 0
        user_song_ids = set(
            Song.objects.filter(users=request.user).values_list('track_id', flat=True)
        )

        while len(genre_tracks) < num_songs and offset < 500:
            try:
                results = sp.search(q=f'genre:"{genre}"', type='track', limit=50, offset=offset)
                tracks = results['tracks']['items']
            except Exception as e:
                logger.error(f"Genre search error: {e}")
                break

            for track in tracks:
                if track['id'] not in user_song_ids:
                    genre_tracks.append(track)
                    if len(genre_tracks) >= num_songs:
                        break
            offset += 50

        if not genre_tracks:
            return HttpResponse(f"No new tracks found for genre: {genre}")

        random.shuffle(genre_tracks)
        genre_track_ids = [t['id'] for t in genre_tracks[:num_songs]]
        new_playlist_id = create_playlist(request, f"{genre} Playlist")
        if new_playlist_id:
            add_tracks_to_playlist(request, new_playlist_id, genre_track_ids)
            return redirect('index')
        return HttpResponse("Failed to create playlist.", status=500)

    return render(request, 'spotifyapp/view_top_genres.html')


def combine_candidates(candidates):
    sorted_items = sorted(candidates.items(), key=lambda item: item[1], reverse=True)
    return [track_id for track_id, _ in sorted_items]


@login_required
def get_recommendations(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect('spotify_login')

    if request.method == 'POST':
        try:
            weight_genres  = int(request.POST.get('weight_genres', 25))
            weight_artists = int(request.POST.get('weight_artists', 25))
            num_songs      = max(1, min(int(request.POST.get('num_songs', 20)), 100))
            playlist_name  = request.POST.get('playlist_name', 'Recommended Playlist')[:100]
            year_filter    = request.POST.get('year_filter', '').strip()
            hipster_mode   = request.POST.get('hipster_mode', 'off') == 'on'
            year_query     = f' year:{year_filter}' if year_filter.isdigit() else ''

            candidate_scores = {}
            user_songs = Song.objects.filter(users=request.user)

            # Genre-based candidates
            genre_counts = {}
            for song in user_songs:
                for g in song.genres.split(','):
                    g = g.strip()
                    if g:
                        genre_counts[g] = genre_counts.get(g, 0) + 1

            top_genres = sorted(genre_counts, key=genre_counts.get, reverse=True)[:5]
            for genre in top_genres:
                try:
                    results = sp.search(
                        q=f'genre:"{genre}"{year_query}', type='track', limit=10
                    )
                    for track in results['tracks']['items']:
                        if hipster_mode and track.get('popularity', 100) > 40:
                            continue
                        candidate_scores[track['id']] = (
                            candidate_scores.get(track['id'], 0) + weight_genres
                        )
                except Exception as e:
                    logger.warning(f"Genre search failed for {genre}: {e}")

            # Artist-based candidates
            artist_counts = {}
            for song in user_songs:
                for a in song.artist_names.split(','):
                    a = a.strip()
                    if a:
                        artist_counts[a] = artist_counts.get(a, 0) + 1

            top_artists = sorted(artist_counts, key=artist_counts.get, reverse=True)[:5]
            for artist in top_artists:
                try:
                    results = sp.search(
                        q=f'artist:"{artist}"{year_query}', type='track', limit=10
                    )
                    for track in results['tracks']['items']:
                        if hipster_mode and track.get('popularity', 100) > 40:
                            continue
                        candidate_scores[track['id']] = (
                            candidate_scores.get(track['id'], 0) + weight_artists
                        )
                except Exception as e:
                    logger.warning(f"Artist search failed for {artist}: {e}")

            sorted_candidates = combine_candidates(candidate_scores)[:num_songs]
            if not sorted_candidates:
                return render(request, 'spotifyapp/recommendations_result.html', {
                    'message': 'No recommendations found. Try different settings.'
                })

            new_playlist_id = create_playlist(request, playlist_name)
            if new_playlist_id:
                add_tracks_to_playlist(request, new_playlist_id, sorted_candidates)
                return render(request, 'spotifyapp/recommendations_result.html', {
                    'message': f'Playlist "{playlist_name}" created with {len(sorted_candidates)} tracks!'
                })
            return HttpResponse("Failed to create playlist.", status=500)

        except (ValueError, TypeError) as e:
            logger.error(f"Invalid recommendation parameters: {e}")
            return HttpResponse("Invalid parameters.", status=400)

    return render(request, 'spotifyapp/recommendations.html')


# ─────────────────────────────────────────────
# Game views
# ─────────────────────────────────────────────
def _generate_lobby_code():
    """Generate a unique 6-char lobby code."""
    for _ in range(10):
        code = ''.join(random.choices('ABCDEFGHJKLMNPQRSTUVWXYZ23456789', k=6))
        if not GameLobby.objects.filter(code=code).exists():
            return code
    raise RuntimeError("Could not generate unique lobby code.")


@login_required
def game_hub(request):
    return render(request, 'spotifyapp/create_game.html')


@login_required
def create_game_lobby(request):
    if request.method == 'POST':
        playlist_link = request.POST.get('playlist_link', '')
        playlist_id = extract_playlist_id(playlist_link)
        if not playlist_id:
            return HttpResponse("Invalid playlist link.", status=400)

        code = _generate_lobby_code()
        GameLobby.objects.create(
            code=code,
            host=request.user,
            playlist_id=playlist_id,
        )
        return redirect('lobby_room', code=code)
    return render(request, 'spotifyapp/create_game.html')


@login_required
def join_game_lobby(request):
    if request.method == 'POST':
        code = request.POST.get('code', '').strip().upper()
        try:
            lobby = GameLobby.objects.get(code=code, is_active=True)
        except GameLobby.DoesNotExist:
            return HttpResponse("Lobby not found.", status=404)
        return redirect('lobby_room', code=lobby.code)
    return render(request, 'spotifyapp/create_game.html')


@login_required
def lobby_room(request, code):
    try:
        lobby = GameLobby.objects.get(code=code, is_active=True)
    except GameLobby.DoesNotExist:
        return HttpResponse("Lobby not found.", status=404)

    players = Player.objects.filter(lobby=lobby).select_related('user')
    return render(request, 'spotifyapp/lobby_room.html', {
        'lobby': lobby,
        'players': players,
    })
