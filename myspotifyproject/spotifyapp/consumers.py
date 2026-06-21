import json
import asyncio
import random
from channels.generic.websocket import AsyncWebsocketConsumer
from asgiref.sync import sync_to_async
from django.contrib.auth.models import User
from .models import GameLobby, Player, GameRound, Guess

class LobbyConsumer(AsyncWebsocketConsumer):
    async def connect(self):
        self.code = self.scope['url_route']['kwargs']['code']
        self.group_name = f"lobby_{self.code}"
        self.user = self.scope["user"]

        await self.channel_layer.group_add(self.group_name, self.channel_name)
        await self.accept()

        await self.add_player()
        await self.send_player_list()

    async def disconnect(self, close_code):
        await self.channel_layer.group_discard(self.group_name, self.channel_name)

    async def receive(self, text_data):
        data = json.loads(text_data)
        action = data.get("action")

        if action == "start_game":
            await self.start_game(data)
            await self.start_letter_reveal_loop()
        elif action == "guess":
            await self.process_guess(data)

    async def send_player_list(self):
        players = await sync_to_async(list)(
            Player.objects.filter(lobby__code=self.code).select_related("user")
        )
        names = [p.user.username for p in players]
        await self.channel_layer.group_send(
            self.group_name,
            {"type": "players_update", "players": names}
        )

    # event ⇒ players list to each client
    async def players_update(self, event):
        await self.send(text_data=json.dumps({
            "type": "players",
            "players": event["players"]
        }))

    # ----------------------  GAME FLOW  ----------------------
    async def start_game(self, _data):
        round_obj = await self.create_round()
        await self.channel_layer.group_send(
            self.group_name,
            {
                "type": "game_round",
                "track_uri": round_obj.track_uri,
                "mask": round_obj.mask,
            }
        )
        await self.start_letter_reveal_loop()

    async def game_round(self, event):
        await self.send(text_data=json.dumps({
            "type": "round",
            "track_uri": event["track_uri"],
            "mask": event["mask"],
        }))

    async def process_guess(self, data):
        guess_text = data.get("guess", "").strip().lower()
        round_obj = await sync_to_async(GameRound.objects.filter(lobby__code=self.code).last)()
        answer = round_obj.answer.lower()

        if guess_text == answer:
            await self.channel_layer.group_send(
                self.group_name,
                {
                    "type": "game_correct_guess",
                    "username": self.user.username,
                    "guess": guess_text
                }
            )

    async def game_correct_guess(self, event):
        await self.send(text_data=json.dumps({
            "type": "correct",
            "user": event["username"],
            "guess": event["guess"]
        }))

    # ------------------  LETTER-REVEAL LOOP  ------------------
    async def start_letter_reveal_loop(self):
        round_obj = await sync_to_async(GameRound.objects.filter(lobby__code=self.code).last)()

        for _ in range(10):
            await asyncio.sleep(5)
            round_obj = await sync_to_async(GameRound.objects.get)(id=round_obj.id)
            new_mask = await sync_to_async(self.reveal_next_letter)(round_obj)

            if new_mask == round_obj.answer:
                break  # finished

            await self.channel_layer.group_send(
                self.group_name, {"type": "update_mask", "mask": new_mask}
            )

    async def update_mask(self, event):
        await self.send(text_data=json.dumps({
            "type": "mask_update",
            "mask": event["mask"]
        }))
        
    @sync_to_async
    def add_player(self):
        lobby = GameLobby.objects.get(code=self.code)
        Player.objects.get_or_create(lobby=lobby, user=self.user)

    @sync_to_async
    def create_round(self):
        lobby = GameLobby.objects.get(code=self.code)
        track_uri = "spotify:track:6habFhsOp2NvshLv26DqMb"
        answer_text = "TAYLOR SWIFT"  # 🔧 Replace later with real track info
        mask = "".join("_" if c.isalnum() else c for c in answer_text)
        return GameRound.objects.create(
            lobby=lobby,
            track_uri=track_uri,
            answer_type="artist",
            mask=mask,
            answer=answer_text
        )
    def reveal_next_letter(self, round_obj):
        mask = round_obj.mask
        answer = round_obj.answer
        unrevealed = [i for i, c in enumerate(mask) if c == '_' and answer[i].isalnum()]

        if not unrevealed:
            return mask  # no more letters to reveal

        idx = random.choice(unrevealed)
        new_mask = mask[:idx] + answer[idx] + mask[idx+1:]
        round_obj.mask = new_mask
        round_obj.save(update_fields=["mask"])
        return new_mask