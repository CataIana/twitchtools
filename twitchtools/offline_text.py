from datetime import timedelta
from time import time
from typing import TYPE_CHECKING, Optional, Union

from disnake import Embed, Message
from disnake.utils import utcnow

from .enums import ChannelCache
from .timedelta import human_timedelta, seconds_to_timestamp
from .video import Video

if TYPE_CHECKING:
    from main import TwitchCallBackBot


def create_twitch_stream_offline_description(bot: 'TwitchCallBackBot', vod: Optional[Video], split_description: list[str], channel_cache: ChannelCache, embed: Embed, message: Message) -> str:
    extracted_game = split_description[1].split('\n')[0]
    if vod:  # Embed timestamp is the stream start time.
        start_time = vod.created_at
        end_time = vod.created_at + timedelta(seconds=vod.duration)
    else:
        start_time = embed.timestamp or message.edited_at or message.created_at
        end_time = utcnow()

    games = [GameUpdateEvent(game_name, game_timestamp)
            for game_name, game_timestamp in channel_cache.get("games", [])]

    titles = [TitleUpdateEvent(title, title_timestamp)
            for title, title_timestamp in channel_cache.get("titles", [])]

    stream_length = f"Stream Length: {human_timedelta(end_time, source=start_time, accuracy=2)}"
    stream_ended_at = f"Ended at: <t:{int(end_time.timestamp())}:f>"
    if len(games) == 1 and len(titles) == 1:
        return f"Game streamed: {extracted_game}\n\n{stream_length}\n{stream_ended_at}"
    else:
        final_embed_description: list[str] = []
        array_to_iterate = sorted(titles + games, key=lambda x: x.timestamp)

        game_title_lookup_table: dict[Union[GameUpdateEvent, TitleUpdateEvent], Union[GameUpdateEvent, TitleUpdateEvent]] = {}

        for cur_item_index, cur_item in enumerate(array_to_iterate, 0):
            best_match = None

            # Find closest match behind our current item
            # Aiming to stop at start of array requires -1 value
            for item2_index in range(cur_item_index, -1, -1):
                item2 = array_to_iterate[item2_index]
                # Check if item is the opposite type and is closer than 5 minutes apart
                if type(item2) != type(cur_item):
                    if abs(cur_item.timestamp - item2.timestamp) <= 300:
                        best_match = item2
                        break

            # Find next matching item and check if closer than previous match with math so we actually get the closest item
            for item3_index in range(cur_item_index, len(array_to_iterate), 1):
                item3 = array_to_iterate[item3_index]
                # Check if opposite types
                if type(item3) != type(cur_item):
                    # If we don't have an existing match we can't do the comparasion
                    if best_match == None:
                        if abs(cur_item.timestamp - item3.timestamp) <= 300:
                            best_match = item3
                    else:
                        # Check if this item is closer than the current best match
                        if abs(item3.timestamp - cur_item.timestamp) < abs(best_match.timestamp - cur_item.timestamp):
                            # Ensure item is closer than 5 minutes apart
                            if abs(cur_item.timestamp - item3.timestamp) <= 300:
                                best_match = item3

            # Value will be None if we couldn't find any matches within 5 minutes of each other
            if best_match != None:
                game_title_lookup_table[cur_item] = best_match

        easy_to_read_array = [(event.name, event.timestamp-array_to_iterate[0].timestamp,
                            'title' if event.is_title else 'game') for event in array_to_iterate]
        bot.log.info(easy_to_read_array)

        for item, matched_item in game_title_lookup_table.items():
            if game_title_lookup_table[matched_item] == item:
                bot.log.info(
                    f"Matched \"{item.name}\" with \"{matched_item.name}\"")

        already_used_items: list[Union[GameUpdateEvent, TitleUpdateEvent]] = []
        # Find a nearby title or game change to pair with the current line

        def get_nearby_game_or_title_change(event: Union[GameUpdateEvent, TitleUpdateEvent]) -> str:
            try:
                if game_title_lookup_table[game_title_lookup_table[event]] == event:
                    matched_event = game_title_lookup_table[event]
                    already_used_items.append(matched_event)
                    return f" and {'title' if matched_event.is_title else 'game'} to **{matched_event.name}**"
            # Before implementation of the 5 minute max match, lookup table would always have a match,
            # it doesn't always now, we can safetly ignore those
            except KeyError:
                pass
            return ""

        timestamp_start_point = array_to_iterate[0].timestamp
        for event in array_to_iterate:
            if event in already_used_items:
                continue
            already_used_items.append(event)
            vod_time_marker_string, vod_time_marker = seconds_to_timestamp(
                event.timestamp-timestamp_start_point)
            if vod:
                vod_string = f"[{vod_time_marker_string}]({vod.url}?t={vod_time_marker})"
            else:
                vod_string = f"{vod_time_marker_string}"
            nearby_game_or_title_change = get_nearby_game_or_title_change(
                event)
            final_embed_description.append(
                f"{vod_string} \\|\\| Changed {'title' if event.is_title else 'game'} to **{event.name}**{nearby_game_or_title_change}")

        final_embed_description.append("")
        final_embed_description.append(stream_length)
        final_embed_description.append(stream_ended_at)
        return '\n'.join(final_embed_description)

def create_twitch_stream_offline_description_legacy(bot: 'TwitchCallBackBot', vod: Optional[Video], split_description: list[str], channel_cache: ChannelCache, embed: Embed, message: Message) -> str:
    extracted_game = split_description[1].split('\n')[0]
    if vod:  # Embed timestamp is the stream start time.
        start_time = vod.created_at
        end_time = vod.created_at + timedelta(seconds=vod.duration)
    else:
        start_time = embed.timestamp or message.edited_at or message.created_at
        end_time = utcnow()

    # List the last 5 games played in the embed
    if games := channel_cache.get("games", None): 
        if len(games) == 1:
            return f"Was streaming {extracted_game} for {human_timedelta(end_time, source=start_time, accuracy=2)}"
        else:
            sliced_games = {key: games[key] for key in list(games.keys())[:5]}
            sliced_games[list(sliced_games.keys())[-1]] += int(time()) - channel_cache.last_game_update
            past_games_list = []
            for game_name, length in sliced_games.items():
                if length == 0:
                    continue
                past_games_list.append(
                    f"{game_name} for ~{human_timedelta(start_time+timedelta(seconds=length), source=start_time, accuracy=2)}")
            extra = " (5 most recent)" if len(games) > 5 else ""
            return f"Was streaming{extra}:" + "\n" + ',\n'.join(past_games_list)
    else:
        # Fallback
        bot.log.warning(
            "Using fallback game extraction")
        return f"Was streaming {extracted_game} for ~{human_timedelta(end_time, source=start_time, accuracy=2)}"


class GameUpdateEvent:
    def __init__(self, name: str, timestamp: int):
        self.name = name
        self.timestamp = timestamp
        self.is_title = False
        self.is_game = True

    def __str__(self) -> str:
        return f"(\"{self.name}\", {self.timestamp}, \"game\")"
    
    def __repr__(self) -> str:
        return f"(name={self.name}, timestamp={self.timestamp}, type=game)"


class TitleUpdateEvent:
    def __init__(self, name: str, timestamp: int):
        self.name = name
        self.timestamp = timestamp
        self.is_title = True
        self.is_game = False

    def __str__(self) -> str:
        return f"(\"{self.name}\", {self.timestamp}, \"title\")"

    def __repr__(self) -> str:
        return f"(name={self.name}, timestamp={self.timestamp}, type=title)"