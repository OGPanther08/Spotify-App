import random, string
import spotipy
from spotipy.oauth2 import SpotifyOAuth, SpotifyOauthError
from django.shortcuts import render, redirect
from django.http import HttpResponse, JsonResponse
from django.core.paginator import Paginator
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User
from django.views.decorators.csrf import csrf_exempt
import environ
import os
import requests
import logging
from myspotifyproject.settings import BASE_DIR
from .models import Song, ListeningHistory, GameLobby, SpotifyToken
from django.db.models import Avg, Count, Q
import time
from django.conf import settings
from django.contrib.auth.decorators import login_required
import time
from django.core.cache import cache
from django.utils import timezone
from datetime import timedelta
from functools import partial


logger = logging.getLogger(__name__)

# Set the timeout value (in seconds)
TIMEOUT = 5
MAX_RETRIES = 3
RATE_LIMIT_WINDOW = 3600  # 1 hour in seconds
MAX_REQUESTS_PER_WINDOW = 1000  # Maximum requests per hour

# Load environment variables
env = environ.Env()
environ.Env.read_env(os.path.join(BASE_DIR, 'secret.env'))

def check_rate_limit(user_id):
    """Check if user has exceeded rate limit"""
    cache_key = f'rate_limit_{user_id}'
    request_count = cache.get(cache_key, 0)
    
    if request_count >= MAX_REQUESTS_PER_WINDOW:
        return False
    
    # Increment counter using atomic operation
    cache.add(cache_key, 0, RATE_LIMIT_WINDOW)  # Only set if doesn't exist
    cache.incr(cache_key)
    return True

# Configure the Spotipy client to use a session with a timeout and connection pooling
session = requests.Session()
adapter = requests.adapters.HTTPAdapter(
    max_retries=MAX_RETRIES,
    pool_connections=100,  # Number of connection pools to cache
    pool_maxsize=100,     # Maximum number of connections to save in the pool
    pool_block=False      # Don't block when pool is depleted, raise error instead
)
session.mount('https://', adapter)
session.request = partial(session.request, timeout=(TIMEOUT, TIMEOUT*2))  # Connect timeout, Read timeout

def spotify_callback(request):
    code = request.GET.get('code')
    if not code:
        return redirect('login')

    sp_oauth = SpotifyOAuth(
        client_id=env('SPOTIPY_CLIENT_ID'),
        client_secret=env('SPOTIPY_CLIENT_SECRET'),
        redirect_uri='https://musicstats-onrender-com.onrender.com/spotify/callback/',
        scope='user-read-private user-read-email streaming playlist-modify-private playlist-modify-public user-library-read user-top-read user-read-recently-played playlist-read-private streaming user-read-email user-read-private user-modify-playback-state user-read-playback-state'
    )

    token_info = sp_oauth.get_access_token(code, as_dict=True)
    if not token_info or 'access_token' not in token_info:
        return redirect('login')

    expires_in = token_info['expires_in']
    expires_at = timezone.now() + timedelta(seconds=expires_in)

    # Fetch Spotify profile for unique ID
    sp = spotipy.Spotify(auth=token_info['access_token'])
    spotify_profile = sp.current_user()
    spotify_user_id = spotify_profile['id']

    # Always try to find or create user by Spotify ID
    user, created = User.objects.get_or_create(
        username=spotify_user_id,
        defaults={
            'email': spotify_profile.get('email', ''),
        }
    )

    # If there was a previous login session, log them out
    if request.user.is_authenticated and request.user != user:
        logout(request)

    # Log the user in
    login(request, user)

    # Save tokens per-user, ensuring we update any existing tokens
    SpotifyToken.objects.update_or_create(
        user=user,
        defaults={
            'access_token': token_info['access_token'],
            'refresh_token': token_info['refresh_token'],
            'token_type': token_info['token_type'],
            'expires_at': expires_at,
        }
    )
    return redirect('view_top_artists')

def spotify_login(request):
    logger.info("Spotify login requested.")
    sp_oauth = SpotifyOAuth(
        client_id=env('SPOTIPY_CLIENT_ID'),
        client_secret=env('SPOTIPY_CLIENT_SECRET'),
        redirect_uri='https://musicstats-onrender-com.onrender.com/spotify/callback/',
        scope='playlist-modify-private playlist-modify-public user-library-read user-top-read user-read-recently-played playlist-read-private streaming user-read-email user-read-private user-modify-playback-state user-read-playback-state'
    )
    auth_url = sp_oauth.get_authorize_url()
    return redirect(auth_url)

def get_spotify_client(request):
    if not request.user.is_authenticated:
        return None
        
    user = request.user
    cache_key = f'spotify_token_{user.id}'
    tokens = cache.get(cache_key)
    
    if tokens is None:
        tokens = SpotifyToken.objects.filter(user=user).select_related('user').first()
        if tokens:
            cache.set(cache_key, tokens, timeout=300)  # Cache for 5 minutes
    
    if not tokens:
        return None

    # refresh if expired or will expire in next 5 minutes
    if tokens.expires_at <= timezone.now() + timedelta(minutes=5):
        # Use a lock to prevent multiple simultaneous refreshes
        refresh_lock_key = f'token_refresh_lock_{user.id}'
        if not cache.get(refresh_lock_key):
            # Set a lock that expires after 30 seconds
            cache.set(refresh_lock_key, True, timeout=30)
            try:
                sp_oauth = SpotifyOAuth(
                    client_id=env('SPOTIPY_CLIENT_ID'),
                    client_secret=env('SPOTIPY_CLIENT_SECRET'),
                    redirect_uri='https://musicstats-onrender-com.onrender.com/spotify/callback/',
                    scope='user-top-read user-read-recently-played playlist-read-private playlist-modify-private playlist-modify-public user-library-read user-read-email user-read-private user-modify-playback-state user-read-playback-state'
                )
                refreshed = sp_oauth.refresh_access_token(tokens.refresh_token)
                tokens.access_token = refreshed['access_token']
                tokens.expires_at = timezone.now() + timedelta(seconds=refreshed['expires_in'])
                tokens.save()
                cache.set(cache_key, tokens, timeout=300)  # Update cache with new token
            except Exception as e:
                logger.error(f"Failed to refresh token for user {user.username}: {e}")
                cache.delete(cache_key)  # Clear invalid cache entry
                return None
            finally:
                cache.delete(refresh_lock_key)  # Release the lock

    # Use connection pooling for Spotify client
    return spotipy.Spotify(auth=tokens.access_token, requests_session=session)

def test_spotify_connection(request):
    logger.info("Testing Spotify connection...")

    sp = get_spotify_client(request)
    if sp is None:
        logger.warning("No Spotify client found, redirecting to login.")
        return redirect('spotify_login')  

    try:
        user_profile = sp.current_user()
        logger.info(f"Successfully retrieved user profile: {user_profile}")
        return JsonResponse(user_profile)
    except spotipy.exceptions.SpotifyException as e:
        logger.error(f"Error connecting to Spotify API: {e}")
        return HttpResponse(f"Error connecting to Spotify API: {e}", status=500)

@csrf_exempt
def login_view(request):
    if request.method == "POST":
        username = request.POST["username"]
        password = request.POST["password"]
        logger.info(f"Login attempt for user: {username}")
        user = authenticate(request, username=username, password=password)
        if user is not None:
            login(request, user)
            logger.info(f"User {username} successfully logged in.")
            return render(request, "spotifyapp/index.html")
        else:
            logger.warning("Invalid login attempt.")
            return HttpResponse("Invalid username or password")
    return render(request, "spotifyapp/login.html")

def logout_view(request):
    logger.info("User logged out.")
    logout(request)
    return redirect("login")

def register_view(request):
    if request.method == "POST":
        form = UserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            logger.info(f"New user registered: {user.username}")
            return redirect("login_view")
        else:
            logger.warning("User registration failed due to invalid form data.")
    else:
        form = UserCreationForm()
    return render(request, "spotifyapp/register.html", {"form": form})

#Function that will get the playlist id from the link
def extract_playlist_id(playlist_link):
    try:
        playlist_id = playlist_link.split('/')[-1].split('?')[0]
        if not playlist_id:
            raise ValueError("Extracted playlist ID is empty.")
        return playlist_id
    except Exception as e:
        logger.error(f"Error extracting playlist ID: {e}")
        return None

#Function that will add a track to my database, so that I don't have to rely as heavily on API calls
@login_required
def get_or_create_song(request, track):
    user = request.user
    try:
        track_id = track.get('id')
        if not track_id:
            logger.warning("Track ID is missing.")
            return None

        song, created = Song.objects.get_or_create(track_id=track_id)

        if created:
            song.track_name = track.get('name', 'Unknown')
            song.artist_names = ', '.join([artist.get('name', 'Unknown') for artist in track.get('artists', [])])
            song.album_art = track.get('album', {}).get('images', [{}])[0].get('url', '')
            song.popularity = track.get('popularity')
            song.release_date = track.get('album', {}).get('release_date', 'Unknown')
            
            genres = []
            for artist in track.get('artists', []):
                artist_id = artist.get('id')
                if artist_id:
                    try:
                        sp = get_spotify_client(request)
                        if not sp:
                            continue
                        artist_info = sp.artist(artist_id)
                        genres.extend(artist_info.get('genres', []))
                    except Exception as e:
                        logger.warning(f"Failed to fetch genres for artist {artist_id}: {e}")
            song.genres = ', '.join(genres)
            song.save()

        if not song.users.filter(id=user.id).exists():
            song.users.add(user)
            song.save()

        return song
    except Exception as e:
        logger.error(f"Error in get_or_create_song: {e}")
        return None


#Function that will show you your top artists
@login_required
def view_top_artists(request, time_range='short_term'):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    top_artists = sp.current_user_top_artists(limit=50, time_range=time_range)['items']

    artists = []
    #Adds all desired info to each artist
    for i, artist in enumerate(top_artists):
        artist_name = artist.get('name', 'Unknown')
        artist_photo = artist['images'][0]['url'] if artist.get('images') else ''
        popularity = artist.get('popularity', 0)
        artists.append((i + 1, artist_name, artist_photo, popularity))

    return render(request, 'spotifyapp/view_top_artists.html', {'artists': artists, 'time_range': time_range})

#Function that will show you your top genres
@login_required
def view_top_genres(request):
    user = request.user
    page_number = request.GET.get("page", 1)

    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")

    cache_key = f"user_top_genres_{user.id}"
    genre_list = cache.get(cache_key)

    if genre_list is None:
        user_songs = Song.objects.filter(users=user)

        genre_counts = {}
        for song in user_songs:
            for g in song.genres.split(","):
                g = g.strip()
                if g:
                    genre_counts[g] = genre_counts.get(g, 0) + 1

        sorted_genres = sorted(genre_counts.items(), key=lambda item: item[1], reverse=True)
        genre_list = []

        for rank, (genre, count) in enumerate(sorted_genres, start=1):
            images, artists = [], []
            seen_artists, seen_imgs = set(), set()

            def push(song):
                if not song.album_art:
                    return False
                art = song.album_art.strip()
                artist = song.artist_names.split(",")[0].strip()
                if art in seen_imgs or artist in seen_artists:
                    return False
                images.append(art)
                artists.append(artist)
                seen_imgs.add(art)
                seen_artists.add(artist)
                return True

            for s in user_songs.filter(album_art__isnull=False).exclude(album_art="").order_by("-popularity"):
                if len(images) >= 4:
                    break
                if s.genres.split(",")[0].strip().lower() == genre.lower():
                    push(s)

            if len(images) < 4:
                for s in user_songs:
                    if len(images) >= 4:
                        break
                    if genre.lower() in [g.strip().lower() for g in s.genres.split(",")]:
                        push(s)

            genre_cache_key = f"spotify_fallback_{genre}"
            fallback_data = cache.get(genre_cache_key)
            if len(images) < 4 and fallback_data:
                for art, artist in fallback_data:
                    if len(images) >= 4:
                        break
                    if art not in seen_imgs and artist not in seen_artists:
                        images.append(art)
                        artists.append(artist)
                        seen_imgs.add(art)
                        seen_artists.add(artist)

            elif len(images) < 4:
                try:
                    results = sp.search(q=f'genre:"{genre}"', type="track", limit=20)
                    fallback_data = []
                    for item in results["tracks"]["items"]:
                        if len(images) >= 4:
                            break
                        art = item["album"]["images"][0]["url"] if item["album"]["images"] else ""
                        main_artist = item["artists"][0]["name"]
                        if art and art not in seen_imgs and main_artist not in seen_artists:
                            images.append(art)
                            artists.append(main_artist)
                            seen_imgs.add(art)
                            seen_artists.add(main_artist)
                            fallback_data.append((art, main_artist))
                    cache.set(genre_cache_key, fallback_data, timeout=60 * 60)
                except spotipy.exceptions.SpotifyException as e:
                    logger.warning("Spotify fallback failed for %s: %s", genre, e)

            while len(images) < 4:
                images.append("https://via.placeholder.com/150?text=No+Image")
                artists.append("Unknown")

            genre_list.append((rank, genre, count, images, artists))

        cache.set(cache_key, genre_list, 60 * 60)

    paginator = Paginator(genre_list, 50)
    page_obj = paginator.get_page(page_number)

    return render(request, "spotifyapp/view_top_genres.html", {"genres": page_obj})

#Function that will add all songs that are in your library to the database, for easier use later
@login_required
def add_all_songs_to_database(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    batch_size = 50
    songs_to_create = []
    user_song_relations = []
    
    # Get existing songs to avoid duplicates
    existing_track_ids = set(Song.objects.filter(users=request.user)
                           .values_list('track_id', flat=True))
    
    try:
        results = sp.current_user_saved_tracks(limit=50)
        while results:
            # Batch collect artist IDs
            all_artist_ids = []
            track_artists = {}
            
            # Collect all artist IDs first
            for item in results['items']:
                track = item['track']
                if track['id'] not in existing_track_ids:
                    track_artists[track['id']] = track['artists']
                    all_artist_ids.extend(artist['id'] for artist in track['artists'])
            
            # Batch request artist details
            artist_genres = {}
            for i in range(0, len(all_artist_ids), 50):
                artist_chunk = all_artist_ids[i:i + 50]
                artists_data = sp.artists(artist_chunk)
                for artist in artists_data['artists']:
                    if artist:
                        artist_genres[artist['id']] = artist.get('genres', [])
            
            # Prepare batch creation
            for item in results['items']:
                track = item['track']
                if track['id'] not in existing_track_ids:
                    track_genre_set = set()
                    for artist in track_artists[track['id']]:
                        track_genre_set.update(artist_genres.get(artist['id'], []))
                    
                    songs_to_create.append(Song(...))
                    user_song_relations.append(track['id'])
                
            # Bulk create when batch size reached
            if len(songs_to_create) >= batch_size:
                Song.objects.bulk_create(songs_to_create, ignore_conflicts=True)
                songs_to_create = []
                # Bulk add user relations
                
            results = sp.next(results) if results['next'] else None

        return HttpResponse(f"Added {len(all_tracks)} songs to the database.")
    except Exception as e:
        logger.error(f"Error adding songs to database: {e}")
        return HttpResponse("Failed to add songs to the database.")

#Function that allows you to view your last 50 songs played
@login_required
def view_last_50_listens(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    try:
        user = request.user
        # Fetch the last 50 recently played tracks from Spotify
        recent_items = sp.current_user_recently_played(limit=50).get('items', [])
        
        songs = []
        for i, item in enumerate(recent_items):
            # Each item from recently played has a 'track' key.
            track = item.get('track')
            if not track:
                continue

            # Save or update the song in the database
            song = get_or_create_song(request, track)
            
            if song:
                # Record the listening event (if you wish to record every fetch)
                ListeningHistory.objects.create(user=user, song=song)
                
                songs.append({
                    'index': i + 1,
                    'track_name': song.track_name,
                    'artist_names': song.artist_names,
                    'album_art': song.album_art,
                    'popularity': song.popularity,
                })
        
        return render(request, 'spotifyapp/view_last_50_songs.html', {
            'songs': songs,
            'time_range': 'Recent Listens'
        })
    except Exception as e:
        logger.error(f"Error in view_last_50_listens: {e}")
        return render(request, 'spotifyapp/view_last_50_songs.html', {
            'songs': []
        })

#Function that allows you to view your top songs,
@login_required
def view_top_songs(request, time_range='short_term'):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    try:
        # Fetch the current user's top tracks from Spotify
        top_tracks = sp.current_user_top_tracks(limit=50, time_range=time_range).get('items', [])
        if not top_tracks:
            logger.warning("No top tracks found.")
            return render(request, 'spotifyapp/view_top_songs.html', {'songs': [], 'time_range': time_range})

        songs = []
        user = request.user  # This is the currently logged in user
        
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

        return render(request, 'spotifyapp/view_top_songs.html', {'songs': songs, 'time_range': time_range})
    except Exception as e:
        logger.error(f"Error in view_top_songs: {e}")
        return render(request, 'spotifyapp/view_top_songs.html', {'songs': [], 'time_range': time_range})


#Function that gets all user tracks (Mostly used to make sure that songs added to new playlists don't already
#exist in your library somewhere, goal is  to add exclusively new tracks.)
def get_all_user_tracks(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    user_tracks = []
    playlists = sp.current_user_playlists()

    for playlist in playlists['items']:
        results = sp.playlist_tracks(playlist['id'])
        for item in results['items']:
            track = item.get('track')
            if track and track.get('id') and not track.get('is_local'):
                user_tracks.append(track['id'])  # Store only the track ID

    # Fetch liked songs and add their IDs to user_tracks
    results = sp.current_user_saved_tracks(limit=50)
    while results:
        for item in results['items']:
            track = item['track']
            if track and track.get('id') and not track.get('is_local'):
                user_tracks.append(track['id'])
        results = sp.next(results) if results['next'] else None

    return user_tracks

#Function that creates a new playlist in Spotify
def create_playlist(request, name):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    try:
        playlist = sp.user_playlist_create(sp.current_user()['id'], name, public=False)
        return playlist['id']
    except spotipy.SpotifyException as e:
        logger.error(f"Spotify API Error: {e}")
        return None
    except Exception as e:
        logger.error(f"Error creating playlist: {e}")
        return None

#Function that adds tracks to a playlist
def add_tracks_to_playlist(request, playlist_id, track_ids):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    try:
        sp.playlist_add_items(playlist_id, track_ids)
    except spotipy.SpotifyException as e:
        logger.error(f"Spotify API Error: {e}")
    except Exception as e:
        logger.error(f"Error adding tracks to playlist: {e}")

#function that creates a playlist based on a genre you choose
@login_required
def create_genre_playlist(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    user = request.user
    if request.method == 'POST':
        genre = request.POST.get('explore_a_genre')
        # Retrieve and convert the number of songs; default to 50 if conversion fails.
        try:
            num_songs = int(request.POST.get('num_songs', 50))
        except ValueError:
            num_songs = 50

#        user_track_ids = get_all_user_tracks()

        genre_tracks = []
        offset = 0
        # Use the num_songs value instead of hardcoding 50
        while len(genre_tracks) < num_songs and offset < 500:  # Limit search to first 500 tracks
            results = sp.search(q=f'genre:"{genre}"', type='track', limit=50, offset=offset)
            tracks = results['tracks']['items']
            for track in tracks:
                track_id = track['id']
                if Song.objects.filter(track_id=track_id, users=request.user).exists():
                    continue                    
                genre_tracks.append(track)
                if len(genre_tracks) >= num_songs:
                    break
            offset += 50

        if not genre_tracks:
            # Handle case where no tracks were found for the genre
            print(f"No tracks found for genre: {genre}")
            return HttpResponse("No tracks found for the specified genre.")

        genre_track_ids = [track['id'] for track in genre_tracks]
        random.shuffle(genre_track_ids)
        playlist_name = f"{genre} Playlist"
        new_playlist_id = create_playlist(request, playlist_name)
        if new_playlist_id:
            # Add up to num_songs tracks instead of 50
            add_tracks_to_playlist(request, new_playlist_id, genre_track_ids[:num_songs])
            return redirect('index')
        else:
            return HttpResponse("Failed to create playlist.")

    return render(request, 'spotifyapp/view_top_genres.html')

#Function that will get the recently played tracks
@login_required
def get_recently_played_tracks(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    try:
        results = sp.current_user_recently_played(limit=50)
        tracks = results['items']
        while results['next']:
            results = sp.next(results)
            tracks.extend(results['items'])

        # Store or update recently played tracks in the database
        for item in tracks:
            track = item['track']
            if track is not None:
                get_or_create_song(request, track)

        return tracks
    except spotipy.SpotifyException as e:
        print(f"Spotify API Error: {e}")
        return []
    except requests.exceptions.RequestException as e:
        print(f"Request error: {e}")
        return []
    except Exception as e:
        print(f"Error fetching recently played tracks: {e}")
        return []

@login_required
def index(request):
    # Get up to 50 songs with album art from the current user
    songs_with_art = Song.objects.filter(
        users=request.user,
        album_art__isnull=False
    ).exclude(album_art="")

    # Randomly sample 10 (or fewer) album arts
    album_art_urls = list(songs_with_art.values_list("album_art", flat=True))
    album_art_urls = random.sample(album_art_urls, min(len(album_art_urls), 50))

    return render(request, 'spotifyapp/index.html', {
        'album_art_urls': album_art_urls,
    })

def combine_candidates(candidates):
    """Given a dict mapping track_id to a score, return a sorted list of track_ids."""
    sorted_items = sorted(candidates.items(), key=lambda item: item[1], reverse=True)
    return [track_id for track_id, score in sorted_items]

@login_required
def get_recommendations(request):
    sp = get_spotify_client(request)
    if not sp:
        return redirect("spotify_login")
    if request.method == "POST":
        try:
            weight_genres   = int(request.POST.get("weight_genres", 25))
            weight_artists  = int(request.POST.get("weight_artists", 25))
            num_songs       = int(request.POST.get("num_songs", 20))
            playlist_name   = request.POST.get("playlist_name", "Recommended Playlist")

            year_filter = request.POST.get("year_filter", "").strip()
            hipster_mode = request.POST.get("hipster_mode", "off") == "on"
            year_query = f' year:{year_filter}' if year_filter else ''

            candidate_scores = {}

            # 1. User's Songs and Top Genres
            user_songs = Song.objects.filter(users=request.user)
            genres = {}
            for song in user_songs:
                for genre in song.genres.split(', '):
                    g = genre.strip()
                    if g:
                        genres[g] = genres.get(g, 0) + 1
            sorted_genres = sorted(genres.items(), key=lambda item: item[1], reverse=True)
            top_genres = [genre for genre, count in sorted_genres[:30]]

            for genre in top_genres:
                query = f'genre:"{genre}"{year_query}'
                if hipster_mode:
                    query = f'tag:hipster album:"{genre}"{year_query}'
                    albums = sp.search(q=query, type='album', limit=20).get('albums', {}).get('items', [])
                    for album in albums:
                        tracks = sp.album_tracks(album.get('id')).get('items', [])
                        for track in tracks:
                            track_id = track.get('id')
                            candidate_scores[track_id] = candidate_scores.get(track_id, 0) + weight_genres
                else:
                    results = sp.search(q=query, type='track', limit=20)
                    for track in results.get('tracks', {}).get('items', []):
                        track_id = track.get('id')
                        candidate_scores[track_id] = candidate_scores.get(track_id, 0) + weight_genres

            # 2. Top Artists
            top_artists = sp.current_user_top_artists(limit=30, time_range='medium_term').get('items', [])
            for artist in top_artists:
                artist_name = artist.get('name')
                query = f'artist:"{artist_name}"{year_query}'
                if hipster_mode:
                    query = f'tag:hipster album:"{artist_name}"{year_query}'
                    albums = sp.search(q=query, type='album', limit=10).get('albums', {}).get('items', [])
                    for album in albums:
                        tracks = sp.album_tracks(album.get('id')).get('items', [])
                        for track in tracks:
                            track_id = track.get('id')
                            candidate_scores[track_id] = candidate_scores.get(track_id, 0) + weight_artists
                else:
                    results = sp.search(q=query, type='track', limit=10)
                    for track in results.get('tracks', {}).get('items', []):
                        track_id = track.get('id')
                        candidate_scores[track_id] = candidate_scores.get(track_id, 0) + weight_artists

            # Combine and sort candidates
            recommended_track_ids = combine_candidates(candidate_scores)

            # Filter out tracks already in the user's library
            overfetch = num_songs * 10  # Overfetch to ensure we get enough unique tracks to add to a playlist
            filtered_track_ids = []
            for track_id in recommended_track_ids[:overfetch]:
                if not Song.objects.filter(track_id=track_id, users=request.user).exists():
                    filtered_track_ids.append(track_id)
                if len(filtered_track_ids) >= num_songs:
                    break

            recommended_tracks = []

            for idx, track_id in enumerate(filtered_track_ids):
                try:
                    track = sp.track(track_id)
                    song_obj = get_or_create_song(track, request.user)
                    if song_obj:
                        recommended_tracks.append({
                            'index': idx + 1,
                            'track_name': song_obj.track_name,
                            'artist_names': song_obj.artist_names,
                            'album_art': song_obj.album_art,
                            'popularity': song_obj.popularity,
                        })
                except Exception as e:
                    logger.error(f"Error fetching details for track {track_id}: {e}")
                    continue

                if len(recommended_tracks) >= num_songs:
                    break

            # Create the playlist and add songs only if we have some
            if filtered_track_ids:
                new_playlist_id = create_playlist(request, playlist_name)
                if new_playlist_id:
                    logger.debug(f"Adding {len(filtered_track_ids[:num_songs])} tracks to playlist {new_playlist_id}")
                    add_tracks_to_playlist(request, new_playlist_id, filtered_track_ids[:num_songs])
                else:
                    logger.warning("Playlist creation failed.")
                    return HttpResponse("Failed to create playlist.")
            else:
                logger.warning("No valid recommended tracks to add to playlist.")

            # Render results
            return render(request, 'spotifyapp/recommendations_result.html', {
                'tracks': recommended_tracks,
            })

        except Exception as e:
            logger.error(f"Error in recommendation algorithm: {e}")
            return render(request, 'spotifyapp/recommendations_result.html', {'tracks': []})

    return render(request, 'spotifyapp/recommendations.html')


### THIS IS FOR THE MULTIPLAYER GAME LOBBY SYSTEM ###

# helper 
def generate_code(size=6):
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=size))

# 2-A  Hub page (GET)
def game_hub(request):
    return render(request, "spotifyapp/create_game.html")   # contains join + host forms

# 2-B  Host a new lobby (POST)
def create_game_lobby(request):
    if request.method != "POST":
        return redirect("game_hub")

    playlist_url = request.POST.get("playlist_url")
    playlist_id  = extract_playlist_id(playlist_url)  # your helper
    if not playlist_id:
        return HttpResponse("Bad playlist URL", status=400)

    code = generate_code()
    GameLobby.objects.create(code=code, host=request.user, playlist_id=playlist_id)
    return redirect("lobby_room", code=code)

# 2-C  Join an existing lobby (POST)
def join_game_lobby(request):
    if request.method != "POST":
        return redirect("game_hub")

    lobby_code = request.POST.get("lobby_code", "").upper().strip()
    try:
        GameLobby.objects.get(code=lobby_code)     # 404 if not found
    except GameLobby.DoesNotExist:
        return HttpResponse("Lobby not found", status=404)

    return redirect("lobby_room", code=lobby_code)

# 2-D  Lobby room (GET) 
def lobby_room(request, code):
    tokens = SpotifyToken.objects.filter(user=request.user).first()
    token = tokens.access_token if tokens else None
    if not token:
        return redirect("spotify_login")

    return render(request, "spotifyapp/lobby_room.html", {
        "code": code,
        "token": token
    })
