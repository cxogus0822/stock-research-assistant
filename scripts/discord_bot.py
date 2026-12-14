"""Owner-only Discord receiver for explicit live order reviews and reservations."""

import argparse
import asyncio
import fcntl
import logging
import os
import signal
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import discord
from discord import app_commands

from backend.app import broker_process
from backend.app.discord_choices import Choices
from backend.app.discord_commands import CommandService, load_connection, read_json, write_private_json
from backend.app.exit_reviews import ExitReviews, review_text
from backend.app.exit_reviews import load_controls as load_exit_controls
from backend.app.korean_manual_broker import ManualBroker
from backend.app.korean_manual_orders import ManualOrders, load_controls
from backend.app.us_manual_orders import USManualBroker, USManualOrders
from backend.app.us_manual_orders import load_controls as load_us_controls

ROOT = Path(__file__).resolve().parents[1]
DIRECTORY = ROOT / "data/discord"
HANDLER_DRAIN_SECONDS = 45.0
_ACTIVE_CLIENT = ContextVar("discord_active_broker_client", default=None)
RETIRED_COMMANDS = {"실주문조회", "실매수검토", "모의주문확인", "모의주문조회", "모의주문취소"}


class ObservedCommandTree(app_commands.CommandTree):
    async def _call(self, interaction):
        if interaction.type != discord.InteractionType.autocomplete:
            return await super()._call(interaction)
        started = time.monotonic()
        self.client.autocomplete_trace(interaction, 'RECEIVED')
        try:
            await super()._call(interaction)
        except Exception as exc:
            self.client.autocomplete_trace(interaction, 'DISPATCH_ERROR', error_type=type(exc).__name__)
            raise
        finally:
            self.client.autocomplete_trace(interaction, 'RESPONSE_CHECK',
                                           acknowledged=interaction.response.is_done(),
                                           elapsed_ms=round((time.monotonic()-started)*1000))


class ExitDecisionView(discord.ui.View):
    def __init__(self, client, review_id):
        super().__init__(timeout=None)
        self.client = client
        self.review_id = review_id
        sell = discord.ui.Button(label="팔기 · 실제 매도 주문", style=discord.ButtonStyle.danger,
                                 custom_id=f"exit:sell:{review_id}")
        decline = discord.ui.Button(label="지금은 안 팔기", style=discord.ButtonStyle.secondary,
                                    custom_id=f"exit:decline:{review_id}")
        sell.callback = self.sell
        decline.callback = self.decline
        self.add_item(sell)
        self.add_item(decline)

    async def sell(self, interaction):
        await self.client.respond_exit(interaction, self.review_id, sell=True)

    async def decline(self, interaction):
        await self.client.respond_exit(interaction, self.review_id, sell=False)


class BriefingClient(discord.Client):
    def __init__(self, config, *, directory=DIRECTORY, sync_commands=False, runtime=None):
        intents = discord.Intents.none()
        intents.guilds = True
        super().__init__(intents=intents, allowed_mentions=discord.AllowedMentions.none(),
                         application_id=int(config["application_id"]), max_messages=None)
        self.config = config
        self.directory = Path(directory)
        self.sync_commands = sync_commands
        self.reservation_task = None
        self.exit_task = None
        self._stopping = False
        self._response_tasks = set()
        self._process_close_task = None
        self.tree = ObservedCommandTree(self)
        self.service = CommandService(config, self.directory)
        # The process owner retains the shared runtime until all Discord tasks
        # and broker sessions finish. Construction does not open a broker client.
        self.manual_orders = ManualOrders(config, self.directory, **(
            {"broker_factory": partial(ManualBroker, runtime=runtime)} if runtime is not None else {}))
        self.us_manual_orders = USManualOrders(config, self.directory, **(
            {"broker_factory": partial(USManualBroker, runtime=runtime)} if runtime is not None else {}))
        self.exit_reviews = ExitReviews(config, self.directory, runtime=runtime)
        self.choices = Choices(config, self.directory)
        self.target_guild = discord.Object(id=int(config["guild_id"]))

        @self.tree.command(name="상태", description="봇 연결과 브리핑 예약·실거래 상태 확인", guild=self.target_guild)
        async def status(interaction: discord.Interaction):
            await self.respond(interaction, "상태")

        @self.tree.command(name="브리핑", description="오늘 저장된 브리핑의 분석 상태 조회", guild=self.target_guild)
        @app_commands.rename(code="종목코드")
        @app_commands.describe(code="생략하면 요약, 입력하면 해당 종목의 근거·가격·위험 상세")
        async def briefing(interaction: discord.Interaction, code: str | None = None):
            await self.respond(interaction, "브리핑", code=code)

        @self.tree.command(name="매수검토", description="실제 매수 전 수량·지정가·현금 확인 · 아직 주문하지 않음", guild=self.target_guild)
        @app_commands.rename(code="종목코드", quantity="수량", limit="지정가", reserve="장시작예약")
        @app_commands.describe(reserve="생략하면 장 전 자동 예약 검토 · True는 다음 장 예약 · False는 즉시 검토", code="회사명·티커 일부 입력 후 선택", limit="종목 선택 후 참고가격 목록에서 선택 또는 직접 입력 · 국내 원/미국 달러")
        async def live_review(interaction: discord.Interaction, code: str, quantity: app_commands.Range[int, 1, 20],
                              limit: str, reserve: bool | None = None):
            await self.respond(interaction, "매수검토", code=code, quantity=quantity, limit=limit, reserve=reserve)

        @self.tree.command(name="실주문확인", description="검토한 지정가·수량으로 실제 돈을 사용해 매수 주문", guild=self.target_guild)
        @app_commands.rename(review_id="확인번호", confirmation="확인문구")
        @app_commands.describe(confirmation="화면 확인 후 즉시 주문은 실제매수, 장 시작 예약은 예약매수 입력")
        async def live_confirm(interaction: discord.Interaction, review_id: str, confirmation: str):
            await self.respond(interaction, "실주문확인", review_id=review_id, confirmation=confirmation)

        @self.tree.command(name="주문조회", description="증권사에 접수된 실주문·부분 체결·취소 상태 조회", guild=self.target_guild)
        @app_commands.rename(review_id="확인번호")
        async def live_lookup(interaction: discord.Interaction, review_id: str):
            await self.respond(interaction, "주문조회", review_id=review_id)

        @self.tree.command(name="실주문연결", description="통신 불명 주문을 본인이 확인한 증권사 주문번호로 연결 · 새 주문 없음", guild=self.target_guild)
        @app_commands.rename(review_id="확인번호", broker_id="증권사주문번호", confirmation="확인문구")
        async def live_link(interaction: discord.Interaction, review_id: str, broker_id: str, confirmation: str):
            await self.respond(interaction, "실주문연결", review_id=review_id, broker_id=broker_id, confirmation=confirmation)

        @self.tree.command(name="실주문취소", description="증권사에 실주문 잔량 취소 요청 · 이미 체결된 수량 제외", guild=self.target_guild)
        @app_commands.rename(review_id="확인번호", confirmation="확인문구")
        @app_commands.describe(confirmation="잔량취소 입력")
        async def live_cancel(interaction: discord.Interaction, review_id: str, confirmation: str):
            await self.respond(interaction, "실주문취소", review_id=review_id, confirmation=confirmation)

        @self.tree.command(name="실주문중지", description="새 실주문 차단 · 접수된 주문은 조회·취소 가능", guild=self.target_guild)
        async def live_stop(interaction: discord.Interaction):
            await self.respond(interaction, "실주문중지")

        async def stock_choices(interaction: discord.Interaction, current: str):
            return await self.autocomplete(interaction, current, kind='stocks')

        async def price_choices(interaction: discord.Interaction, current: str):
            return await self.autocomplete(interaction, current, kind='prices')

        async def order_choices(interaction: discord.Interaction, current: str):
            return await self.autocomplete(interaction, current, kind='orders')

        briefing.autocomplete('code')(stock_choices)
        live_review.autocomplete('code')(stock_choices)
        live_review.autocomplete('limit')(price_choices)
        for command in (live_confirm, live_lookup, live_link, live_cancel):
            command.autocomplete('review_id')(order_choices)

        @self.tree.error
        async def command_error(interaction, error):
            # Never log exception bodies: they may include an interaction webhook token.
            await self.safe_error(interaction)

    def autocomplete_trace(self, interaction, stage, **details):
        # Never persist tokens, raw payloads, typed text, or personal identifiers.
        data = getattr(interaction, 'data', None) or {}
        context = {'application_id': interaction.application_id, 'user_id': interaction.user.id,
                   'guild_id': interaction.guild_id, 'channel_id': interaction.channel_id}
        row = {'at': datetime.now(timezone.utc).isoformat(), 'stage': stage,
               'command': str(data.get('name', ''))[:32],
               'field': next((str(o.get('name', ''))[:32] for o in data.get('options', []) if o.get('focused')), ''),
               'market': self.choices.market(context),
               'application_match': str(interaction.application_id) == self.config['application_id'],
               'owner_match': str(interaction.user.id) == self.config['owner_user_id'],
               'guild_match': str(interaction.guild_id) == self.config['guild_id'], **details}
        try:
            path = self.directory / 'autocomplete-runtime.json'
            recent = read_json(path, 200000).get('events', []) if path.exists() else []
            write_private_json(path, {'events': (recent + [row])[-60:]})
        except (OSError, ValueError, TypeError):
            pass

    async def autocomplete(self, interaction, current, *, kind):
        context = {'application_id': interaction.application_id, 'user_id': interaction.user.id,
                   'guild_id': interaction.guild_id, 'channel_id': interaction.channel_id}
        try:
            if load_connection(self.directory / 'connection.json') != self.config:
                self.autocomplete_trace(interaction, 'CONFIG_CHANGED', kind=kind)
                return []
            if kind == 'prices':
                code = getattr(interaction.namespace, '종목코드', None)
                rows = self.choices.prices(context, current, code=code)
            elif kind == 'orders':
                rows = self.choices.orders(context, current, command=interaction.command.name)
            else:
                rows = self.choices.stocks(context, current, domestic_only=kind == 'domestic')
            self.autocomplete_trace(interaction, 'CHOICES_READY', kind=kind, count=len(rows))
            return [app_commands.Choice(name=name, value=value) for name, value in rows]
        except (OSError, ValueError, TypeError, KeyError) as exc:
            self.autocomplete_trace(interaction, 'CHOICES_ERROR', kind=kind, error_type=type(exc).__name__)
            return []

    def state(self, status, **extra):
        try:
            manual_enabled = load_controls(self.directory)['enabled']
        except (OSError, ValueError):
            manual_enabled = False
        try:
            us_enabled = load_us_controls(self.directory / 'us-orders')['enabled']
        except (OSError, ValueError):
            us_enabled = False
        write_private_json(self.directory / "bot-runtime.json", {
            "status": status, "pid": os.getpid(), "updated_at": datetime.now(timezone.utc).isoformat(),
            "guild_id": self.config["guild_id"], "channel_id": self.config["channel_id"],
            "schedule_enabled": self.config["schedule_enabled"], "live_trading_enabled": False,
            "manual_live_enabled": manual_enabled, "us_manual_live_enabled": us_enabled,
            "broadcast_enabled": self.config["send_enabled"], **extra})
        print(status, flush=True)

    async def setup_hook(self):
        if not self.user or str(self.user.id) != self.config["bot_id"]:
            raise ValueError("BOT_ID_MISMATCH")
        channel = await self.fetch_channel(int(self.config["channel_id"]))
        if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != self.config["guild_id"]:
            raise ValueError("CHANNEL_MISMATCH")
        if self.config.get("us_channel_id"):
            overseas = await self.fetch_channel(int(self.config["us_channel_id"]))
            if not isinstance(overseas, discord.TextChannel) or str(overseas.guild.id) != self.config["guild_id"]:
                raise ValueError("US_CHANNEL_MISMATCH")
        if self.config.get("exit_channel_id"):
            exits = await self.fetch_channel(int(self.config["exit_channel_id"]))
            if not isinstance(exits, discord.TextChannel) or str(exits.guild.id) != self.config["guild_id"]:
                raise ValueError("EXIT_CHANNEL_MISMATCH")
        for review in self.exit_reviews.sent():
            self.add_view(ExitDecisionView(self, review["id"]), message_id=int(review["message_id"]))
        expected = {command.name for command in self.tree.get_commands(guild=self.target_guild)}
        remote = await self.tree.fetch_commands(guild=self.target_guild)
        if self.sync_commands:
            # sync replaces the guild's commands; don't delete unrelated existing commands.
            if any(command.name not in expected | RETIRED_COMMANDS or command.type != discord.AppCommandType.chat_input
                   for command in remote):
                raise ValueError("UNRELATED_COMMANDS_EXIST")
            await self.tree.sync(guild=self.target_guild)
            remote = await self.tree.fetch_commands(guild=self.target_guild)
        if {command.name for command in remote} != expected:
            raise ValueError("COMMAND_REGISTRATION_REQUIRED")
        write_private_json(self.directory / "registered-commands.json", {
            "guild_id": self.config["guild_id"],
            "commands": [{"name": command.name, "id": str(command.id),
                          "options": command.to_dict().get("options", [])} for command in remote],
            "verified_at": datetime.now(timezone.utc).isoformat()})
        self.state("COMMANDS_VERIFIED")

    async def on_ready(self):
        if self._stopping:
            return
        if self.reservation_task is None or self.reservation_task.done():
            self.reservation_task = asyncio.create_task(self.reservation_loop())
        if self.exit_task is None or self.exit_task.done():
            self.exit_task = asyncio.create_task(self.exit_loop())
        self.state("READY")

    async def exit_loop(self):
        token = _ACTIVE_CLIENT.set(self)
        try:
            while not self._stopping and not self.is_closed():
                try:
                    write_private_json(self.directory / 'exit-runtime.json', {
                        'status': 'CHECKING', 'checked_at': datetime.now(timezone.utc).isoformat()})
                    if self.is_ready() and load_connection(self.directory / 'connection.json') == self.config:
                        try:
                            controls = load_exit_controls(self.directory)
                            if not controls['enabled'] or not controls['ai_data_sharing_enabled']:
                                await asyncio.sleep(900)
                                continue
                            if not self.config.get('exit_channel_id'):
                                write_private_json(self.directory / 'exit-runtime.json', {
                                    'status': 'WAITING_FOR_CHANNEL',
                                    'checked_at': datetime.now(timezone.utc).isoformat()})
                                await asyncio.sleep(900)
                                continue
                            await self.exit_reviews.prepare_plans()
                        except ValueError as exc:
                            if str(exc) in ('EXIT_CONTROLS_DISABLED', 'AI_DATA_SHARING_DISABLED'):
                                await asyncio.sleep(900)
                                continue
                            raise
                        try:
                            await self.exit_reviews.scan()
                        except ValueError as exc:
                            if str(exc) != 'EXIT_CONTROLS_DISABLED':
                                raise
                        await self.send_exit_reviews()
                        write_private_json(self.directory / 'exit-runtime.json', {
                            'status': 'RUNNING', 'checked_at': datetime.now(timezone.utc).isoformat()})
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    write_private_json(self.directory / 'exit-runtime.json', {
                        'status': 'CHECK_FAILED', 'error_type': type(exc).__name__,
                        'checked_at': datetime.now(timezone.utc).isoformat()})
                await asyncio.sleep(900)
        finally:
            _ACTIVE_CLIENT.reset(token)

    async def send_exit_reviews(self):
        controls = load_exit_controls(self.directory)
        if (not self.exit_reviews.pending() or self._stopping or not controls['enabled']
                or not controls['ai_data_sharing_enabled']):
            return
        exit_channel = self.config.get('exit_channel_id')
        if not exit_channel:
            raise ValueError('EXIT_CHANNEL_NOT_CONFIGURED')
        channel = await self.fetch_channel(int(exit_channel))
        if not isinstance(channel, discord.TextChannel) or str(channel.guild.id) != self.config['guild_id']:
            raise ValueError('EXIT_CHANNEL_MISMATCH')
        for row in self.exit_reviews.pending():
            if self._stopping or datetime.now(timezone.utc) >= datetime.fromisoformat(row['expires_at']):
                continue
            if not self.exit_reviews.mark_sending(row['id']):
                continue
            view = ExitDecisionView(self, row['id'])
            message = await channel.send(review_text(row), view=view,
                                         allowed_mentions=discord.AllowedMentions.none(), suppress_embeds=True)
            self.exit_reviews.mark_sent(row['id'], message.id, channel.id)

    async def respond_exit(self, interaction, review_id, *, sell):
        if self._stopping:
            return
        task = asyncio.create_task(self._respond_exit(interaction, review_id, sell=sell),
                                   name='discord_exit_operation')
        self._response_tasks.add(task)
        task.add_done_callback(self._response_tasks.discard)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            await broker_process.await_cleanup(task)
            raise

    async def _respond_exit(self, interaction, review_id, *, sell):
        token = _ACTIVE_CLIENT.set(self)
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if load_connection(self.directory / 'connection.json') != self.config:
                raise ValueError('CONNECTION_CHANGED_RESTART_REQUIRED')
            row = (await self.exit_reviews.sell(review_id, interaction) if sell
                   else self.exit_reviews.decline(review_id, interaction))
            status = row['status']
            if status == 'ACCEPTED':
                result = ('토스증권에 지정가 매도 주문을 접수했습니다. **체결 완료는 아닙니다.** '
                          f"{row['symbol']} {row['quantity']}주 · 최저 지정가 {row['limit']} "
                          f"· 증권사 주문번호 `{row['broker_id']}`. 토스 주문 내역에서 체결·미체결을 확인해주세요.")
            elif status == 'DECLINED':
                result = '이번 매도 제안을 거절했습니다. 주문은 보내지 않았습니다.'
            elif status == 'EXPIRED':
                result = '이 매도 제안은 만료됐습니다. 주문은 보내지 않았습니다.'
            elif status == 'UNKNOWN':
                result = '매도 주문의 접수 여부를 확인할 수 없습니다. **다시 누르지 말고** 토스 주문 내역을 확인해주세요.'
            elif status in ('BLOCKED', 'REJECTED'):
                result = '매도 주문이 보류되거나 증권사에서 거절됐습니다. 토스 주문 내역을 확인해주세요.'
            else:
                result = f'이 매도 제안은 이미 {status} 상태입니다. 새 주문은 보내지 않았습니다.'
            await interaction.edit_original_response(content=result, allowed_mentions=discord.AllowedMentions.none())
            if status in ('ACCEPTED', 'DECLINED', 'EXPIRED', 'UNKNOWN', 'BLOCKED', 'REJECTED'):
                try:
                    await interaction.message.edit(view=None)
                except Exception:
                    pass
        except ValueError as exc:
            explanations = {
                'EXIT_UNAUTHORIZED': '이 매도 버튼은 계좌 소유자만 사용할 수 있습니다.',
                'EXIT_MARKET_CLOSED': '지금은 정규장이 열려 있지 않아 주문하지 않았습니다.',
                'EXIT_PRICE_BELOW_LIMIT': '현재 매수호가가 제안한 최저 지정가보다 낮아 주문하지 않았습니다.',
                'EXIT_HOLDING_CHANGED': '보유 수량이 제안 당시와 달라 주문하지 않았습니다.',
                'EXIT_NOT_SELLABLE': '증권사 매도 가능 수량이 부족해 주문하지 않았습니다.',
                'EXIT_OTHER_ORDER_OPEN': '이 종목의 다른 미체결 주문이 있어 주문하지 않았습니다.',
                'EXIT_ORDER_ALREADY_PENDING': '이 종목의 매도 주문이 이미 접수됐거나 확인 중입니다.',
            }
            await interaction.edit_original_response(content=explanations.get(str(exc),
                '현재 조건을 다시 확인할 수 없어 주문하지 않았습니다. 새 매도 제안을 기다려주세요.'),
                allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            await self.safe_error(interaction)
        finally:
            _ACTIVE_CLIENT.reset(token)

    async def reservation_loop(self):
        token = _ACTIVE_CLIENT.set(self)
        try:
            await self._reservation_loop()
        finally:
            _ACTIVE_CLIENT.reset(token)

    async def _reservation_loop(self):
        while not self._stopping and not self.is_closed():
            try:
                status = 'WAITING_FOR_CONNECTION'
                if self.is_ready():
                    if load_connection(self.directory / 'connection.json') != self.config:
                        status = 'CONFIG_CHANGED_RESTART_REQUIRED'
                    else:
                        for service in (self.manual_orders, self.us_manual_orders):
                            if self._stopping:
                                break
                            await asyncio.wait_for(service.process_reservations(), timeout=40)
                        status = 'RUNNING'
                write_private_json(self.directory / 'reservation-runtime.json', {
                    'status': status, 'checked_at': datetime.now(timezone.utc).isoformat()})
            except Exception as exc:
                # Persist only the class; broker/network exception text can contain credentials.
                write_private_json(self.directory / 'reservation-runtime.json', {
                    'status': 'CHECK_FAILED', 'error_type': type(exc).__name__,
                    'checked_at': datetime.now(timezone.utc).isoformat()})
            await asyncio.sleep(15)

    def request_close(self):
        """Stop admission synchronously, and keep one process cleanup task."""
        self._stopping = True
        if self._process_close_task is None:
            self._process_close_task = asyncio.create_task(self._drain_and_close(), name="discord_process_close")
            # Signals can initiate this before the owner awaits close. Consume
            # the exception here without changing what the owner later observes.
            self._process_close_task.add_done_callback(
                lambda done: None if done.cancelled() else done.exception())
        return self._process_close_task

    async def _drain_and_close(self):
        reservation = self.reservation_task
        exit_task = self.exit_task
        if exit_task is not None:
            if not exit_task.done():
                exit_task.cancel()
            await asyncio.gather(exit_task, return_exceptions=True)
            self.exit_task = None
        if reservation is not None:
            if not reservation.done():
                reservation.cancel()
            await asyncio.gather(reservation, return_exceptions=True)
            self.reservation_task = None
        handlers = tuple(self._response_tasks)
        if handlers:
            _, pending = await asyncio.wait(handlers, timeout=HANDLER_DRAIN_SECONDS)
            for task in pending:
                task.cancel()
            # The operation tasks own every manual wait_for child. Await their
            # cancellation cleanup before closing Discord or releasing a lease.
            await asyncio.gather(*handlers, return_exceptions=True)
        await super().close()

    async def close(self):
        task = self.request_close()
        if _ACTIVE_CLIENT.get() is self or asyncio.current_task() is task:
            # A command/manual descendant requesting shutdown must return so its
            # tracked operation can finish. The external owner awaits this task.
            return
        await broker_process.await_cleanup(task)

    async def __aexit__(self, *_):
        # discord.Client.__aexit__ may bypass close when its own HTTP close task
        # already exists. Always retain our drain/cancellation ownership here.
        await self.close()

    async def on_resumed(self):
        self.state("READY")

    async def on_disconnect(self):
        self.state("DISCONNECTED")

    async def on_error(self, event_method, *args, **kwargs):
        self.state("EVENT_ERROR")

    async def safe_error(self, interaction):
        try:
            text = ("처리 결과를 확인하지 못했습니다. 실주문 확인·취소 중이었다면 접수됐을 수 있으니 "
                    "`/주문조회`와 토스 주문 내역을 확인해주세요. 주문을 자동 재전송하지 않습니다.")
            if interaction.response.is_done():
                await interaction.edit_original_response(content=text, allowed_mentions=discord.AllowedMentions.none())
            else:
                await interaction.response.send_message(text, ephemeral=True,
                                                        allowed_mentions=discord.AllowedMentions.none())
        except Exception:
            print("RESPONSE_FAILED", flush=True)

    async def respond(self, interaction, command, **arguments):
        if self._stopping:
            return
        # Track the operation itself, not discord.py's possibly longer-lived
        # dispatch task. Context propagates to manual wait_for child tasks.
        task = asyncio.create_task(self._respond_tracked(interaction, command, **arguments),
                                   name="discord_command_operation")
        self._response_tasks.add(task)
        task.add_done_callback(self._response_tasks.discard)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            try:
                await broker_process.await_cleanup(task)
            except asyncio.CancelledError:
                pass
            raise

    async def _respond_tracked(self, interaction, command, **arguments):
        token = _ACTIVE_CLIENT.set(self)
        try:
            return await self._respond(interaction, command, **arguments)
        finally:
            _ACTIVE_CLIENT.reset(token)

    async def _respond(self, interaction, command, **arguments):
        context = {"application_id": interaction.application_id, "user_id": interaction.user.id,
                   "guild_id": interaction.guild_id, "channel_id": interaction.channel_id,
                   "interaction_id": interaction.id}
        try:
            # Recheck local controls on every request; never silently enable a changed configuration.
            current = load_connection(self.directory / "connection.json")
            if current != self.config:
                raise ValueError("CONNECTION_CHANGED_RESTART_REQUIRED")
            if command in RETIRED_COMMANDS:
                notice = ('이전 명령 이름은 삭제됐습니다. /주문조회에서 기존 주문과 예약을 조회해주세요.'
                          if command == '실주문조회' else
                          '이 명령은 삭제됐습니다. /매수검토에서 실제 매수 검토·장 시작 예약을 진행해주세요. 주문은 하지 않았습니다.')
                await interaction.response.send_message(
                    notice,
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                return
            if command == '매수검토' and arguments.get('limit') == '참고가격없음':
                if self.choices.market(context) is None:
                    raise ValueError('UNAUTHORIZED_ORDER_CONTEXT')
                await interaction.response.send_message(
                    '선택한 항목은 안내 문구입니다. 먼저 종목을 선택한 뒤 지정가 목록을 확인해주세요. '
                    '참고가격이 없으면 /브리핑을 확인하거나 지정가를 숫자로 직접 입력해주세요. 주문은 하지 않았습니다.',
                    ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
                return
            if command in ("매수검토", "실주문확인", "주문조회", "실주문취소", "실주문중지", "실주문연결"):
                manual = (self.us_manual_orders if str(interaction.channel_id) == self.config.get('us_channel_id')
                          else self.manual_orders)
                manual.authorize(context)
                await interaction.response.defer(ephemeral=True, thinking=True)
                try:
                    result = await asyncio.wait_for(manual.handle(command, context, **arguments), timeout=40)
                except ValueError as exc:
                    messages = {"MANUAL_LIVE_DISABLED":"새 실주문 기능이 꺼져 있습니다.",
                                "EXPLICIT_LIVE_CONFIRMATION_REQUIRED":"검토한 가격·수량에 동의하면 확인문구에 실제매수 를 입력해주세요.",
                                "EXPLICIT_RESERVATION_CONFIRMATION_REQUIRED":"예약 시간·가격·수량을 확인한 뒤 확인문구에 예약매수 를 입력해주세요.",
                                "RESERVATION_SESSION_UNAVAILABLE":"다음 정규장 일정을 확인하지 못했습니다. 예약은 저장하지 않았습니다.",
                                "RESERVATION_CALENDAR_INVALID":"거래소 일정 확인이 필요해 예약을 보류했습니다.",
                                "CALENDAR_STALE":"최신 거래일 일정을 확인하지 못했습니다. 잠시 후 새로 검토해주세요.",
                                "EXPLICIT_CANCEL_CONFIRMATION_REQUIRED":"취소하려면 확인문구에 잔량취소 를 입력해주세요.",
                                "UNRESOLVED_LIVE_ORDER":"접수 여부가 불명확한 기존 주문이 있어 새 주문을 막았습니다. 토스 주문 내역을 확인해주세요.",
                                "BROKER_BUSY":"다른 증권사 조회가 진행 중입니다. 잠시 후 다시 시도해주세요.",
                                "ORDER_REVIEW_BUSY":"다른 주문 요청을 처리 중입니다. 잠시 후 조회해주세요.",
                                "INVALID_REVIEW_ID":"실주문 검토 화면의 확인번호를 입력해주세요.",
                                "REVIEW_NOT_FOUND":"본인의 실주문 확인번호를 찾지 못했습니다.",
                                "INVALID_ORDER_INPUT":"종목코드·1~20주·지정가를 확인해주세요.",
                                "INVALID_AMOUNT":"지정가를 숫자로 입력해주세요. 국내는 원, 미국은 달러입니다.",
                                "INTEGER_KRW_REQUIRED":"국내주식 지정가는 원 단위 정수로 입력해주세요.",
                                "UNSUPPORTED_STOCK":"이 채널에서 지원하는 거래소의 보통주만 매수할 수 있습니다.",
                                "INVALID_TICK_SIZE":"지정가가 호가 단위에 맞지 않습니다."}
                    if str(exc) not in messages:
                        raise
                    result={"content":messages[str(exc)]}
                await interaction.edit_original_response(content=result['content'], allowed_mentions=discord.AllowedMentions.none())
                return
            result = self.service.handle(command, context, **arguments)
            await interaction.response.send_message(result["content"], ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none(),
                                                    suppress_embeds=True)
            for page in result.get("additional_contents", []):
                await interaction.followup.send(page, ephemeral=True,
                                                allowed_mentions=discord.AllowedMentions.none(),
                                                suppress_embeds=True)
            if result["status"] not in ("DENIED", "INVALID_INPUT", "UNKNOWN_COMMAND"):
                path = self.directory / "last-command.json"
                receipt = read_json(path, 16000)
                if receipt["interaction_id"] == str(interaction.id):
                    receipt["response_delivery"] = "ACCEPTED"
                    write_private_json(path, receipt)
        except Exception:
            await self.safe_error(interaction)


async def run(sync_commands, register_only=False, *, runtime=None, shared_broker_root=None):
    broker_process.validate_broker_process_options(runtime=runtime, shared_broker_root=shared_broker_root)
    config = load_connection(DIRECTORY / "connection.json")
    with (DIRECTORY / "bot.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Register-only never needs a broker, even with the explicit root option.
        async with broker_process.broker_process_scope(
            runtime=None if register_only else runtime,
            shared_broker_root=None if register_only else shared_broker_root,
        ) as shared:
            client = BriefingClient(config, sync_commands=sync_commands,
                **({"runtime": shared} if shared is not None else {}))
            loop = asyncio.get_running_loop()
            owner = asyncio.current_task()
            registered = []

            def signal_close():
                task = client.request_close()
                def finished(done):
                    if (done.cancelled() or done.exception() is not None) and not owner.done():
                        owner.cancel()
                task.add_done_callback(finished)

            try:
                for signum in (signal.SIGTERM, signal.SIGINT):
                    loop.add_signal_handler(signum, signal_close)
                    registered.append(signum)
                client.state("STARTING")
                async with client:
                    if register_only:
                        await client.login(config["bot_token"])
                    else:
                        await client.start(config["bot_token"], reconnect=True)
            finally:
                try:
                    await client.close()
                finally:
                    for signum in registered:
                        loop.remove_signal_handler(signum)
                    client.state("STOPPED")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sync-commands", action="store_true", help="Register supported commands in the selected guild")
    parser.add_argument("--register-only", action="store_true", help="Register commands and exit without starting Gateway")
    parser.add_argument("--shared-broker-root", type=Path,
                        help="Explicit absolute guardian root; no legacy fallback")
    args = parser.parse_args()
    # Library request errors may contain URLs with interaction tokens. Log only our fixed event names.
    logging.disable(logging.CRITICAL)
    try:
        options = {"shared_broker_root": args.shared_broker_root} if args.shared_broker_root is not None else {}
        asyncio.run(run(args.sync_commands or args.register_only, args.register_only, **options))
    except Exception:
        print("BOT_START_FAILED: 연결 정보·권한·기존 실행 상태를 확인해주세요.", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
