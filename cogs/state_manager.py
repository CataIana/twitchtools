from datetime import timedelta
from time import time
from typing import TYPE_CHECKING, Union

import disnake
from dateutil import parser
from disnake.ext import commands
from disnake.utils import utcnow

from twitchtools import (AlertOrigin, PartialUser, PartialYoutubeUser, Stream,
                         TitleEvent, User, YoutubeUser, YoutubeVideo,
                         YoutubeVideoType, human_timedelta, seconds_to_timestamp,
                         Callback, YoutubeCallback, GameUpdateEvent, TitleUpdateEvent)
from twitchtools.enums import ChannelCache, YoutubeChannelCache

if TYPE_CHECKING:
    from main import TwitchCallBackBot

TWITCH_PURPLE = 9520895 # Hex #9146FF
YOUTUBE_RED = 16711680 # Hex FF0000

class StreamStateManager(commands.Cog):
    def __init__(self, bot):
        self.bot: TwitchCallBackBot = bot
        super().__init__()
        self.ignore_cooldowns: bool = False  # Used for debugging/development

    async def on_title_change(self, event: TitleEvent):
        await self.bot.wait_until_ready()
        await self.bot.wait_until_db_ready()
        title_callback = await self.bot.db.get_title_callback(event.broadcaster)
        title_cache = await self.bot.db.get_title_cache(event.broadcaster)
        old_title = title_cache.title  # Get cached information for streamer, or none
        old_game = title_cache.game

        updated = []  # Quick way to make the dynamic embed title
        if event.title != old_title:
            updated.append("title")
        if event.game != old_game:
            updated.append("game")

        if updated == []:  # If for some reason neither the title or game updated, just ignore
            return

        title_cache.title = event.title
        title_cache.game = event.game

        await self.bot.db.write_title_cache(event.broadcaster, title_cache)

        if stream := await self.bot.tapi.get_stream(event.broadcaster.username, origin=AlertOrigin.callback):
            return await self.title_change_update_alerts(event, stream, old_game, old_title)

        if not title_callback: return

        user = await self.bot.tapi.get_user(user_id=event.broadcaster.id)
        # Create embed for discord
        embed = disnake.Embed(
            url=f"https://twitch.tv/{event.broadcaster.username}", colour=TWITCH_PURPLE, timestamp=utcnow())
        if event.title != old_title:
            embed.add_field(name="Old Title", value=old_title, inline=True)
            embed.add_field(name="New Title", value=event.title, inline=True)
        if event.game != old_game:
            embed.add_field(name="Old Game", value=old_game, inline=True)
            embed.add_field(name="New Game", value=event.game, inline=True)
        embed.set_author(name=f"{event.broadcaster.display_name} updated their {' and '.join(updated)}!",
                         url=f"https://twitch.tv/{event.broadcaster.username}", icon_url=user.avatar)
        embed.set_footer(text="Mew")

        self.bot.log.info(f"[Twitch] {event.broadcaster.username} => TITLE UPDATE")

        # Send embed to each defined channel
        for alert_info in title_callback.alert_roles.values():
            if c := self.bot.get_channel(alert_info.notif_channel_id):
                if alert_info.role_id is None:
                    role_mention = ""
                elif alert_info.role_id == "everyone":
                    role_mention = "@everyone"
                else:
                    role_mention = f"<@&{alert_info.role_id}>"
                try:
                    await c.send(f"{role_mention}", embed=embed)
                except disnake.Forbidden:
                    pass
                except disnake.HTTPException:
                    pass

    async def on_streamer_offline(self, streamer: Union[User, PartialUser]):
        await self.bot.wait_until_ready()
        await self.bot.wait_until_db_ready()
        channel_cache = await self.bot.db.get_channel_cache(streamer)
        callback = await self.bot.db.get_callback(streamer)

        if not callback: return
        if not self.is_live(channel_cache): return

        self.bot.log.info(f"[Twitch]{self.is_catchup(streamer)} {streamer.display_name} => OFFLINE")

        await self.set_channels_offline(callback, channel_cache)
        await self.set_twitch_alerts_offline(streamer, channel_cache)

        channel_cache.pop("live_channels", None)
        if channel_cache.get("live_alerts", []) != []:
            channel_cache.reusable_alerts = channel_cache.live_alerts
        channel_cache.pop("live_alerts", None)
        channel_cache.pop("stream_id", None)
        channel_cache.is_live = False
        channel_cache.pop("games", None)
        channel_cache.pop("titles", None)
        channel_cache.pop("last_game_update", None)
        channel_cache.pop("last_title_update", None)

        # Update cache
        await self.bot.db.write_channel_cache(streamer, channel_cache)

    async def on_youtube_streamer_offline(self, channel: Union[YoutubeUser, PartialYoutubeUser]):
        await self.bot.wait_until_ready()
        await self.bot.wait_until_db_ready()
        # Due to lack of an event, only catchup will trigger this
        channel_cache = await self.bot.db.get_yt_channel_cache(channel)
        callback = await self.bot.db.get_yt_callback(channel)
        if not callback: return
        if not self.is_live(channel_cache): return
        self.bot.log.info(f"[Youtube]{self.is_catchup(channel)} {channel.display_name} => OFFLINE")
        await self.set_channels_offline(callback, channel_cache)
        await self.set_youtube_alerts_offline(channel, channel_cache)

        channel_cache.pop("live_channels", None)
        if channel_cache.get("live_alerts", []) != []:
            channel_cache.reusable_alerts = channel_cache.live_alerts
        channel_cache.pop("live_alerts", None)
        channel_cache.pop("video_id", None)
        channel_cache.is_live = False
        channel_cache.pop("last_update", None)

        # Update cache
        await self.bot.db.write_yt_channel_cache(channel, channel_cache)

    async def on_streamer_online(self, stream: Stream):
        await self.bot.wait_until_ready()
        await self.bot.wait_until_db_ready()

        channel_cache = await self.bot.db.get_channel_cache(stream.user)
        callback = await self.bot.db.get_callback(stream.user)
        on_cooldown = self.on_cooldown(channel_cache.get("alert_cooldown", 0))

        # Do not re-run this function is the streamer is already live
        if self.is_live(channel_cache):
            if stream.origin == AlertOrigin.callback:
                self.bot.log.info(f"[Twitch] Callback received for {stream.user.display_name} while live, ignoring")
            return

        if on_cooldown:  # There is a 10 minute cooldown between alerts, but live channels will still be created
            self.bot.log.info(f"[Twitch] Notification cooldown active for {stream.user.display_name}, restoring old channels/messages")

        self.bot.log.info(f"[Twitch]{self.is_catchup(stream)} {stream.user.display_name} => ONLINE")

        # Update cached display name
        if callback.display_name != stream.user.display_name:
            callback.display_name = stream.user.display_name
            await self.bot.db.write_callback(stream.user, callback)

        # Create embed message
        stream.user = await self.bot.tapi.get_user(user=stream.user)
        embed = self.get_stream_embed(stream)

        live_channels, live_alerts = await self.send_live_alerts_and_channels(stream, embed, callback, channel_cache)

        # Finally, combine all data into channel cache, and update the file
        time_int = int(time())
        channel_cache = {
            "alert_cooldown": int(time()),
            "user_login": stream.user.username,
            "stream_id": stream.stream_id,
            "is_live": True,
            "live_channels": live_channels,
            "live_alerts": live_alerts,
            "last_title_update": time_int,
            "last_game_update": time_int,
            "games": [(stream.game, time_int)],
            "titles": [(stream.title, time_int)]
        }

        # await write_channel_cache(channel_cache)
        await self.bot.db.write_channel_cache(stream.user, channel_cache)

    async def on_youtube_streamer_online(self, video: YoutubeVideo):
        await self.bot.wait_until_ready()
        await self.bot.wait_until_db_ready()

        # Ignore these for now
        if video.type in [YoutubeVideoType.scheduled_premiere, YoutubeVideoType.scheduled_stream]:
            return

        channel_cache = await self.bot.db.get_yt_channel_cache(video.channel)
        callback = await self.bot.db.get_yt_callback(video.channel)
        on_cooldown = self.on_cooldown(channel_cache.get("alert_cooldown", 0))

        # Update title details if streamer is already live
        if self.is_live(channel_cache):
            if video.origin == AlertOrigin.catchup:
                await self.update_youtube_title(video, channel_cache)
            elif video.origin == AlertOrigin.callback:
                self.bot.log.info(f"[Youtube] Callback received for {video.user.display_name} while live, ignoring")
            return

        if on_cooldown:  # There is a 10 minute cooldown between alerts, but live channels will still be created
            self.bot.log.info(f"[Youtube] Notification cooldown active for {video.user.display_name}, restoring old channels/messages")

        self.bot.log.info(f"[Youtube{' Premiere' if video.type == YoutubeVideoType.premiere else ' Stream'}]{self.is_catchup(video)} {video.user.display_name} => ONLINE")

        # Update cached display name
        if callback.display_name != video.user.display_name:
            callback.display_name = video.user.display_name
            await self.bot.db.write_yt_callback(video.user, callback)

        # Create embed message
        video.user = await self.bot.yapi.get_user(video.user)
        embed = self.get_stream_embed(video)

        live_channels, live_alerts = await self.send_live_alerts_and_channels(video, embed, callback, channel_cache)

        # Finally, combine all data into channel cache, and update the file
        channel_cache = {
            "alert_cooldown": int(time()),
            "channel_id": video.channel.id,
            "video_id": video.id,
            "is_live": True,
            "live_channels": live_channels,
            "live_alerts": live_alerts,
            "last_update": int(time())
        }

        # await write_channel_cache(channel_cache)
        await self.bot.db.write_yt_channel_cache(video.user, channel_cache)

    def on_cooldown(self, alert_cooldown: int) -> bool:
        if int(time()) - alert_cooldown < 600 and not self.ignore_cooldowns:
            return True
        return False

    def is_live(self, channel_cache: Union[ChannelCache, YoutubeChannelCache]) -> bool:
        # To reduce the likelyhood of strange errors, clarify this.
        if channel_cache.get("is_live", False):
            return True

    async def send_live_alerts_and_channels(self, item: Union[Stream, YoutubeVideo], embed: disnake.Embed, callback: Union[Callback, YoutubeCallback], channel_cache: Union[ChannelCache, YoutubeChannelCache]) -> tuple[list, list]:
        SelfOverride, DefaultRole, OverrideRole = self.get_overwrites()
        on_cooldown = self.on_cooldown(channel_cache.get("alert_cooldown", 0))

        live_channels = []
        live_alerts = []
        reuse_done = False
        for guild_id, alert_info in callback.alert_roles.items():
            guild = self.bot.get_guild(int(guild_id))
            if guild is None:
                continue

            user_escaped = item.user.display_name.replace('_', r'\_')

            if isinstance(item, YoutubeVideo):
                if item.type == YoutubeVideoType.premiere and not alert_info.enable_premieres:
                    continue
                message = f"{user_escaped} is live on Youtube!"
                link = f"https://youtube.com/watch?v={item.id}"
            else:
                message = f"{user_escaped} is live on Twitch!"
                link = f"https://twitch.tv/{item.user.username}"

            # Format role mention
            if alert_info.role_id == "everyone":
                role_mention = f" {guild.default_role}"
            elif alert_info.role_id == None:
                role_mention = ""
            else:
                role = guild.get_role(alert_info.role_id)
                role_mention = f" {role.mention}"

            if not on_cooldown:  # Send live alert if not on alert cooldown, and append channel id and message id to channel cache
                alert_channel_id = alert_info.get("notif_channel_id", None)
                alert_channel = self.bot.get_channel(alert_channel_id)
                if alert_channel is not None:
                    try:
                        live_alert = await alert_channel.send(alert_info.get("custom_message", message)+role_mention, embed=embed)
                        live_alerts.append(
                            {"channel": live_alert.channel.id, "message": live_alert.id})
                    except disnake.Forbidden:
                        pass
                    except disnake.HTTPException:
                        pass
            elif not reuse_done:
                self.bot.log.debug(
                    f"Running alert reuse for {item.user.display_name}")
                if channel_cache.get("reusable_alerts", None) is not None:
                    for alert in channel_cache.reusable_alerts:
                        alert_channel_id = alert.get("channel", None)
                        alert_channel = self.bot.get_channel(alert_channel_id)
                        if alert_channel is not None:
                            try:
                                alert_message = await alert_channel.fetch_message(alert.get("message"))
                            except disnake.NotFound:
                                pass
                            else:
                                try:
                                    user_escaped = item.user.display_name.replace(
                                        '_', r'\_')
                                    live_alert = await alert_message.edit(content=alert_info.get("custom_message", message)+role_mention, embed=embed)
                                    live_alerts.append(
                                        {"channel": live_alert.channel.id, "message": live_alert.id})
                                except disnake.Forbidden:
                                    pass
                                except disnake.HTTPException:
                                    pass
                # Since reuse is all done in the first iteration, don't waste time doing it again
                reuse_done = True

            match alert_info.mode:
                case 0:  # Temporary live channel mode

                    # Create channel overrides
                    NewChannelOverrides = {self.bot.user: SelfOverride}
                    if alert_info.role_id != "everyone":
                        NewChannelOverrides[guild.default_role] = DefaultRole
                    if alert_info.role_id is not None and alert_info.role_id != "everyone":
                        NewChannelOverrides[role] = OverrideRole

                    # Create temporary channel and add channel id to channel cache
                    try:
                        channel = await guild.create_text_channel(f"🔴{item.user.display_name.lower()}", overwrites=NewChannelOverrides, position=0)
                        if channel:
                            user_escaped = item.user.display_name.replace(
                                '_', r'\_')
                            await channel.send(f"{user_escaped} is live! {link}")
                            live_channels.append(channel.id)
                    except disnake.Forbidden:
                        self.bot.log.warning(
                            f"Error creating text channels for {item.user.display_name} in guild {guild.name}")

                # Notification is already sent, nothing needed to be done
                case 1:
                    pass

                # Permanent channel. Do the same as above, but modify the existing channel, instead of making a new one
                case 2:
                    channel = self.bot.get_channel(alert_info["channel_id"])
                    if channel is not None:
                        try:
                            await channel.edit(name="🔴now-live")
                            live_channels.append(channel.id)
                        except disnake.Forbidden:
                            self.bot.log.warning(
                                f"Error updating channels for {item.user.display_name} in guild {channel.guild.name}")
                    else:
                        self.bot.log.warning(
                            f"Persistent channel not found for {item.user.display_name}")
        return live_channels, live_alerts

    async def update_youtube_title(self, video: YoutubeVideo, channel_cache: YoutubeChannelCache):
        if video.id == channel_cache.video_id:
            title_cache = await self.bot.db.get_yt_title_cache(video.channel)
            # Only the title can be updated in an embed.
            if title_cache.title != video.title:
                title_cache.title = video.title
                await self.bot.db.write_yt_title_cache(video.channel, title_cache)
                await self.bot.ratelimit_request(video.user)
                video.user = await self.bot.yapi.get_user(video.user)
                embed = self.get_stream_embed(video)
                await self.update_alert_messages(channel_cache, embed)
    
    async def update_alert_messages(self, channel_cache: Union[ChannelCache, YoutubeChannelCache], embed: disnake.Embed):
        for m in channel_cache.get("live_alerts", []):
            if channel := self.bot.get_channel(m.get("channel", None)):
                try:
                    message = await channel.fetch_message(m.get("message", None))
                    await message.edit(embed=embed)
                except disnake.NotFound:
                    pass
                except disnake.Forbidden:
                    pass
    
    def get_overwrites(self) -> tuple[disnake.PermissionOverwrite, disnake.PermissionOverwrite, disnake.PermissionOverwrite]:
        # Permission overrides
        # Make sure the bot has permission to access the channel
        SelfOverride = disnake.PermissionOverwrite()
        SelfOverride.view_channel = True
        SelfOverride.send_messages = True
        DefaultRole = disnake.PermissionOverwrite()  # Deny @everyone access
        DefaultRole.view_channel = False
        DefaultRole.send_messages = False
        # Give users with the role access to view only
        OverrideRole = disnake.PermissionOverwrite()
        OverrideRole.view_channel = True
        return SelfOverride, DefaultRole, OverrideRole

    def is_catchup(self, user: Union[User, YoutubeUser]) -> str:
        return ' [Catchup]' if user.origin == AlertOrigin.catchup else ''

    async def set_channels_offline(self, callback: Union[Callback, YoutubeCallback], channel_cache: Union[ChannelCache, YoutubeChannelCache]):
        """Iterate through all live channels, if applicable, either deleting them or renaming them to stream-offline depending on mode"""
        for channel_id in channel_cache.get("live_channels", []):
            if channel := self.bot.get_channel(channel_id):
                try:
                    match callback.alert_roles[str(channel.guild.id)].mode:
                        case 0:
                            await channel.delete()
                        case 2:
                            await channel.edit(name="stream-offline")
                except disnake.Forbidden:
                    continue
                except disnake.HTTPException:
                    continue

    async def set_twitch_alerts_offline(self, streamer: User, channel_cache: ChannelCache):
        """Just like channels, iterate through the sent live alerts, make them past tense,
            and list out various details such as the past titles/games, the stream length and when it ended."""
        # Find a vod to make the embed link to, sometimes they may not exist, we will just leave the channel link if it doesn't
        vod = None
        if stream_id := channel_cache.get("stream_id", None):
            vod = await self.bot.tapi.get_video_from_stream_id(streamer, stream_id)

        for alert_ids in channel_cache.get("live_alerts", []):
            if channel := self.bot.get_channel(alert_ids["channel"]):
                try:  # Try to get the live alerts message, skipping if not found
                    message = await channel.fetch_message(alert_ids["message"])
                except disnake.NotFound:
                    continue
                # Get the live alert embed, skipping it was removed, or something else happened
                if len(message.embeds) < 1:
                    continue
                embed = message.embeds[0]
                # Replace the applicable strings with past tense phrasing
                embed.set_author(name=f"{streamer.display_name} is now offline", url=embed.author.url, icon_url=embed.author.icon_url)
                embed.url = vod.url if vod else embed.url
                split_description = embed.description.split('Streaming ', 1) if embed.description else ['']
                if len(split_description) > 1:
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
                        embed.description = f"Game streamed: {extracted_game}\n\n{stream_length}\n{stream_ended_at}"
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
                        self.bot.log.info(easy_to_read_array)

                        for item, matched_item in game_title_lookup_table.items():
                            if game_title_lookup_table[matched_item] == item:
                                self.bot.log.info(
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
                        embed.description = '\n'.join(final_embed_description)
                    try:
                        await message.edit(content=f"{streamer.display_name} is now offline", embed=embed)
                    except disnake.Forbidden:
                        continue

    async def set_youtube_alerts_offline(self, channel: YoutubeUser, channel_cache: YoutubeChannelCache):
        """Just like channels, iterate through the sent live alerts, and make them past tense."""
        for alert_ids in channel_cache.get("live_alerts", []):
            if c := self.bot.get_channel(alert_ids["channel"]):
                try:  # Try to get the live alerts message, skipping if not found
                    message = await c.fetch_message(alert_ids["message"])
                except disnake.NotFound:
                    continue
                # Get the live alert embed, skipping it was removed, or something else happened
                if len(message.embeds) < 1:
                    continue
                embed = message.embeds[0]
                # Replace the applicable strings with past tense phrasing
                embed.set_author(name=f"{channel.display_name} is now offline", url=embed.author.url, icon_url=embed.author.icon_url)
                video_end_time = await self.bot.yapi.has_video_ended(channel_cache.video_id)
                end_time = parser.parse(video_end_time) if video_end_time else utcnow()
                embed.description = f"Was streaming for {'~' if not video_end_time else ''}{human_timedelta(end_time, source=embed.timestamp, accuracy=2)}"
                try:
                    await message.edit(content=f"{channel.display_name} is now offline", embed=embed)
                except disnake.Forbidden:  # In case something weird happens
                    continue

    def get_stream_embed(self, item: Union[Stream, TitleEvent, YoutubeVideo], **kwargs) -> disnake.Embed:
        if isinstance(item, Stream):
            embed = disnake.Embed(
                title=item.title, url=f"https://twitch.tv/{item.user.name}",
                description=f"Streaming {item.game}\n[Watch Stream](https://twitch.tv/{item.user.name})",
                colour=TWITCH_PURPLE, timestamp=item.started_at)
            embed.set_author(name=f"{item.user.display_name} is now live on Twitch!",
                             url=f"https://twitch.tv/{item.user.name}", icon_url=item.user.avatar)
        
        elif isinstance(item, TitleEvent):
            embed = disnake.Embed(
                title=item.title, url=f"https://twitch.tv/{item.broadcaster.username}",
                description=f"Streaming {item.game}\n[Watch Stream](https://twitch.tv/{item.broadcaster.name})",
                colour=TWITCH_PURPLE, timestamp=kwargs["stream"].started_at)
            embed.set_author(name=f"{item.broadcaster.display_name} is now live on Twitch!",
                             url=f"https://twitch.tv/{item.broadcaster.username}", icon_url=kwargs["stream"].user.avatar)

        elif isinstance(item, YoutubeVideo):
            embed = disnake.Embed(
                title=item.title, url=f"https://youtube.com/watch?v={item.id}",
                description=f"[Watch Stream](https://youtube.com/watch?v={item.id})",
                colour=YOUTUBE_RED, timestamp=item.started_at)
            embed.set_author(name=f"{item.user.display_name} is now live on Youtube!",
                             url=f"https://youtube.com/watch?v={item.id}", icon_url=item.user.avatar_url)
        
        embed.set_footer(text="Mew")
        return embed

    async def title_change_update_alerts(self, event: TitleEvent, stream: Stream, old_game: str, old_title: str):
        await self.bot.ratelimit_request(event.broadcaster)
        # channel_cache = await get_channel_cache()
        channel_cache = await self.bot.db.get_channel_cache(stream.user)
        stream_user = await self.bot.tapi.get_user(user=stream.user)
        if stream_user:
            stream.user = stream_user
        embed = self.get_stream_embed(event, stream=stream)        
        await self.update_alert_messages(channel_cache, embed)

        should_write_to_db = False

        # Add new game to games list if applicable
        if channel_cache.get("games", None) and event.game != old_game:
            # We want when the value started existing, the below commented code sets it when it stopped existed, which isn't desirable for the current setup
            # if channel_cache.games[-1][0] == old_game:
            #     channel_cache.games.pop()
            #     channel_cache.games.append((old_game, int(time())))
            # else:
            #     self.bot.log.warning("Did not pop last game, didn't match")
            #     self.bot.log.warning(channel_cache.games)
            channel_cache.games.append((event.game, int(time())))
            channel_cache.last_game_update = int(time())

            should_write_to_db = True

        # Store titles in cache to be displayed once offline
        if channel_cache.get("titles", None) and event.title != old_title:
            # We want when the value started existing, the below commented code sets it when it stopped existed, which isn't desirable for the current setup
            # if channel_cache.titles[-1][0] == old_title:
            #     channel_cache.titles.pop()
            #     channel_cache.titles.append((old_title, int(time()) ))
            # else:
            #     self.bot.log.warning("Did not pop last title, didn't match")
            #     self.bot.log.warning(channel_cache.titles)
            channel_cache.titles.append((event.title, int(time())))
            channel_cache.last_title_update = int(time())

            should_write_to_db = True

        if should_write_to_db:
            await self.bot.db.write_channel_cache(stream.user, channel_cache)


def setup(bot):
    bot.add_cog(StreamStateManager(bot))
