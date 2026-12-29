"""CampaignBuilderAgent — the flagship campaign-assembly agent.

It interviews the user and assembles an AdConnect campaign step by step, following
the product wizard: Sending Channel → Segments → Message → Cost → Confirmation.

Each turn:
1. Load the accumulated CampaignDraft (latest `campaign_draft` artifact).
2. Apply the user's action (channel pick, audience suggestion, creative pick,
   submit) or merge a free-text message into the draft.
3. Recompute the reach/price forecast.
4. Advance to the first incomplete wizard step and ask the next question, offering
   one-click actions (suggest audience, generate creatives, submit…).
5. Persist the updated draft (once, centrally) and tag the reply with a sticky
   stage so follow-ups continue here.

Guardrail: the agent assembles and edits a draft autonomously but performs no
irreversible action. "Submit for moderation" only flips the draft status — it
never launches the campaign or charges the wallet.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from agents.base import AgentContext, AgentResult
from schemas import CTA_LABEL, META_PLACEMENTS, CampaignDraft, ChatAction, WhatsAppButton, WhatsAppCard
from tools import context
from tools import creative_gen
from tools import creatives as creatives_tool
from tools import naming
from tools.brief import fill_audience_from_hint, merge_updates, update_draft_from_message
from tools.catalog import CHANNELS, SEGMENTS_BY_ID, is_network_channel, match_segments
from tools.forecast import apply_forecast

logger = logging.getLogger(__name__)

NAME = "campaign_builder"
DESCRIPTION = "Собирает рекламную кампанию AdConnect по шагам мастера: канал → сегменты → сообщение → стоимость → подтверждение."
SUPPORTED_INTENTS = ("build_campaign",)

# Sticky stage tag — keeps the dialogue inside this agent until the draft is submitted.
STAGE = "collect_campaign"


async def execute(ctx: AgentContext) -> AgentResult:
    started = time.perf_counter()
    action_id = ctx.action.id if ctx.action else None
    await ctx.emit("step_started", detail=f"CampaignBuilder: action={action_id or 'message'}")

    draft = _load_draft(ctx)
    prior_step = draft.step  # the step the user was answering this turn
    if draft.goal is None:
        # ctx.message is the campaign goal only on a free-text turn. On an action
        # turn it carries text that belongs to that action (e.g. the audience hint
        # of autofill_audience) and must never become the goal — the goal is shown
        # as the ad copy in the creative preview and in the summary.
        goal = ctx.inputs.get("goal") or ("" if action_id else ctx.message)
        draft.goal = (goal or "").strip()[:200] or None

    # 1. Apply the turn. Actions either return a specialized result (suggest /
    #    generate / submit) or just mutate the draft (None → standard step flow).
    result: AgentResult | None = None
    if action_id:
        result = await _handle_action(ctx, draft, action_id)
    elif ctx.message.strip():
        await update_draft_from_message(draft, ctx.message, history=ctx.history)
        # Infer the Meta objective from the RAW request (the LLM may summarize the
        # goal and drop intent words like "заявки"); never downgrade a specific one.
        inferred = _infer_objective(ctx.message)
        if inferred != "traffic":
            draft.meta.objective = inferred
        # A free-text reply on the brief step confirms it (the message describes the
        # campaign; product/goal/objective are extracted above).
        if prior_step == "brief":
            draft.brief_confirmed = True
        # A free-text reply while on the segments step is the user describing their
        # audience → count it as an explicit audience decision.
        if prior_step == "segments":
            draft.segments.audience_confirmed = True

    # 2. Standard path: forecast + advance the wizard to the next question.
    if result is None:
        apply_forecast(draft)
        draft.step = draft.current_step()
        if draft.step == "confirmation" and not draft.name:
            draft.name = await naming.generate_campaign_name(
                draft.product, draft.goal,
                channel=draft.channel, audience=draft.segments.matched_segment_name,
            )
        result = _respond_for_step(draft)

    # 3. Persist the draft once and attach it to the result.
    artifact = await _persist(ctx, draft)
    result.artifacts = [artifact]

    await ctx.emit(
        "step_completed",
        detail=f"step={draft.step} reach={draft.audience_reach} in {(time.perf_counter()-started)*1000:.0f}ms",
        metadata={"step": draft.step, "reach": draft.audience_reach},
    )
    return result


# ── Meta creative helpers ───────────────────────────────────────────────────────

_FORMAT_LABEL = {"feed": "Лента", "stories": "Истории", "reels": "Reels", "whatsapp": "WhatsApp"}
_FORMAT_DEFAULT_MEDIA = {"feed": "image", "stories": "image", "reels": "video", "whatsapp": "image"}
_FORMAT_ORDER = ("feed", "stories", "reels", "whatsapp")

# WhatsApp Business marketing template formats.
_WA_FORMAT_LABEL = {"single": "одно сообщение", "carousel": "карусель", "text": "текст + кнопки"}


def _effective_placements(draft: CampaignDraft) -> list[str]:
    """Placements that ads actually run on (all of them under Advantage+ placements)."""
    if draft.meta.advantage_placements:
        return list(META_PLACEMENTS)
    return draft.meta.placements


def _available_formats(placements: list[str]) -> list[str]:
    """Creative formats offered for the given placements (mirrors the canvas)."""
    out: list[str] = []
    if any(p in placements for p in ("facebook", "instagram", "messenger")):
        out.append("feed")
    if "facebook" in placements or "instagram" in placements:
        out += ["stories", "reels"]
    if "whatsapp" in placements:
        out.append("whatsapp")  # WhatsApp Status (9:16) + Click-to-WhatsApp chat
    return [f for f in _FORMAT_ORDER if f in out] or ["feed"]


# ── Actions ───────────────────────────────────────────────────────────────────

async def _handle_action(ctx: AgentContext, draft: CampaignDraft, action_id: str) -> AgentResult | None:
    """Apply a one-click action.

    Returns a specialized AgentResult for actions that produce their own message
    (suggest_audience / generate_creatives / submit_campaign), or None for simple
    mutations (channel / segment / creative pick) so `execute` runs the standard
    step response.
    """
    payload = (ctx.action.payload if ctx.action else {}) or {}

    if action_id == "select_objective":
        obj = payload.get("objective")
        if obj in ("awareness", "traffic", "engagement", "leads", "sales"):
            draft.meta.objective = obj
        draft.brief_confirmed = True
        return None

    if action_id == "confirm_brief":
        draft.brief_confirmed = True
        return None

    if action_id == "select_channel":
        if payload.get("channel") in ("sms", "email", "meta", "whatsapp"):
            draft.channel = payload["channel"]
        return None

    if action_id == "select_wa_sender":
        mode = payload.get("sender_mode")
        if mode in ("shared", "dedicated"):
            draft.whatsapp.sender_mode = mode
        return None

    if action_id == "toggle_wa_auto_reply":
        draft.whatsapp.auto_reply_enabled = not draft.whatsapp.auto_reply_enabled
        return None

    if action_id == "generate_wa_carousel":
        return await _generate_wa_carousel(ctx, draft)

    if action_id == "toggle_lookalike":
        draft.meta.lookalike = not draft.meta.lookalike
        return None

    if action_id == "select_segment":
        seg = SEGMENTS_BY_ID.get(str(payload.get("segment_id")))
        if seg:
            merge_updates(draft, dict(seg.spec))
            draft.segments.matched_segment_id = seg.id
            draft.segments.matched_segment_name = seg.name
            draft.segments.audience_confirmed = True
        return None

    if action_id == "keep_audience":
        # User chose to continue with the current/whole-base audience.
        draft.segments.audience_confirmed = True
        return None

    if action_id == "select_creative":
        text = payload.get("text")
        idx = payload.get("index")
        if not text and isinstance(idx, int) and 0 <= idx < len(draft.message.variants):
            text = draft.message.variants[idx]
        if text:
            draft.message.text = str(text)
        return None

    if action_id == "skip_creatives":
        if not draft.message.variants:
            subject = naming.clean_subject(draft.product, draft.goal)
            draft.message.variants = await creatives_tool.generate_creatives(
                product=subject, goal=draft.goal, channel=draft.channel or "sms", lang=ctx.lang,
            )
        draft.message.text = draft.message.variants[0] if draft.message.variants else \
            "Специальное предложение — подробности по ссылке."
        return None

    if action_id == "select_format":
        fmt = payload.get("format")
        if fmt in ("feed", "stories", "reels", "whatsapp"):
            draft.channel = "meta"
            draft.meta.creative.format = fmt
            if draft.meta.creative.media_type == "none":
                draft.meta.creative.media_type = _FORMAT_DEFAULT_MEDIA[fmt]
        return None

    if action_id == "suggest_audience":
        return await _suggest_audience(ctx, draft)

    if action_id == "autofill_audience":
        return await _autofill_audience(ctx, draft)

    if action_id == "generate_creatives":
        return await _generate_creatives(ctx, draft)

    if action_id == "generate_creative_image":
        media_type = "video" if payload.get("media_type") == "video" else "image"
        prompt = payload.get("prompt") if isinstance(payload.get("prompt"), str) else None
        return await _generate_meta_creative(ctx, draft, media_type=media_type, prompt=prompt)

    if action_id == "submit_campaign":
        return await _submit(ctx, draft)

    return None  # unknown action — fall through to the standard step response


async def _suggest_audience(ctx: AgentContext, draft: CampaignDraft) -> AgentResult:
    query = " ".join(filter(None, [draft.goal, draft.product, ctx.message]))
    matches = match_segments(query, limit=3)
    await ctx.emit("tool_called", detail=f"match_segments → {len(matches)} segment(s)")

    lines = ["Вот подходящие сегменты абонентской базы оператора:\n"]
    actions: list[ChatAction] = []
    for m in matches:
        seg = m.segment
        reach = f"{seg.reach:,}".replace(",", " ")
        lines.append(f"- **{seg.name}** — {seg.description} Охват ≈ {reach}.")
        actions.append(ChatAction(
            id="select_segment", label=f"Выбрать: {seg.name}", kind="primary",
            payload={"segment_id": seg.id},
        ))
    lines.append("\nВыберите сегмент или опишите аудиторию своими словами.")
    apply_forecast(draft)
    return _wrap(draft, "\n".join(lines), actions, substep="audience")


async def _autofill_audience(ctx: AgentContext, draft: CampaignDraft) -> AgentResult:
    """Canvas «Подобрать аудиторию»: fill the audience params and stay on the step.

    Only segment fields are written — the hint describes the audience, not the
    brief. The audience is deliberately left *unconfirmed*: the user reviews the
    filled fields and moves on with «Продолжить», so the canvas does not jump to
    the next step on its own.
    """
    hint = (ctx.message or "").strip()
    if hint:
        await fill_audience_from_hint(draft, hint, history=ctx.history)
    if not _audience_hint(draft):
        # Nothing usable in the hint → derive the parameters from the brief via
        # the operator segment catalog (spec fields only, no segment binding).
        # Only a real keyword match counts: match_segments falls back to the
        # broadest segments (score 0.3) for any input, and pasting their spec in
        # would look like a pick while being pure noise.
        query = " ".join(filter(None, [draft.product, draft.goal, hint]))
        matches = [m for m in match_segments(query, limit=1) if m.score > 0.3] if query else []
        if matches:
            merge_updates(draft, dict(matches[0].segment.spec))
            await ctx.emit("tool_called", detail=f"match_segments → {matches[0].segment.id}")
    apply_forecast(draft)
    # Держим мастер на шаге аудитории: даже если сегмент уже был выбран раньше
    # (audience_confirmed / matched_segment_id), подбор параметров не должен
    # перебрасывать холст на следующий шаг — пользователь листает сам.
    draft.step = "segments"

    filled = _audience_hint(draft)
    reach = f"{draft.audience_reach:,}".replace(",", " ")
    msg = (
        (f"Заполнил параметры аудитории: **{filled}**.\n\n" if filled
         else "Пока не хватает данных для подбора — опишите аудиторию словами или задайте параметры на холсте.\n\n")
        + f"Охват ≈ **{reach}**. Проверьте параметры на холсте и нажмите «Продолжить», когда всё верно."
    )
    return _wrap(draft, msg, [
        ChatAction(id="keep_audience", label="Продолжить с этой аудиторией", kind="primary", payload={}),
        ChatAction(id="suggest_audience", label="Показать сегменты оператора", kind="default", payload={}),
    ], substep="audience")


async def _copy_context(ctx: AgentContext, draft: CampaignDraft) -> dict[str, Any]:
    """Full brief for creative generation: product, company, offer, objective, audience."""
    profile: dict[str, Any] = {}
    if hasattr(ctx.store, "get_profile"):
        try:
            profile = await ctx.store.get_profile()
        except Exception:  # pragma: no cover - defensive
            profile = {}
    audience = context.audience_description_from_draft(draft) or \
        (draft.segments.matched_segment_name or ", ".join(draft.segments.interests))
    return {
        "product": naming.clean_subject(draft.product, draft.goal) or profile.get("default_product"),
        "goal": draft.goal,
        "channel": draft.channel or "sms",
        "audience": audience,
        "company": draft.company or profile.get("company_name"),
        "offer": draft.offer,
        "key_message": draft.key_message,
        "cta": CTA_LABEL.get(draft.cta_type) if draft.cta_type else None,
        "objective": draft.meta.objective,
        "tone": profile.get("tone"),
        "lang": ctx.lang,
    }


async def _generate_creatives(ctx: AgentContext, draft: CampaignDraft) -> AgentResult:
    channel = draft.channel or "sms"
    variants = await creatives_tool.generate_creatives(**await _copy_context(ctx, draft))
    draft.message.variants = variants
    await ctx.emit("tool_called", detail=f"generate_creatives → {len(variants)} variant(s)")

    noun = "объявления" if is_network_channel(channel) else "сообщения"
    lines = [f"Сгенерировал варианты {CHANNELS[channel].label} — {noun}:\n"]
    actions: list[ChatAction] = []
    for i, v in enumerate(variants):
        lines.append(f"{i + 1}. {v}")
        actions.append(ChatAction(
            id="select_creative", label=f"Вариант {i + 1}", kind="primary",
            payload={"index": i, "text": v},
        ))
    lines.append("\nВыберите вариант или пришлите свой текст.")
    apply_forecast(draft)
    return _wrap(draft, "\n".join(lines), actions, substep="message")


def _wa_default_buttons(draft: CampaignDraft, lang: str = "ru") -> list[WhatsAppButton]:
    """Default card button — a link button from the brief CTA, else a quick reply."""
    if draft.destination_url and draft.cta_type in ("site", "lead"):
        label = ("Visit website" if draft.cta_type == "site" else "Apply now") if lang == "en" else ("Перейти на сайт" if draft.cta_type == "site" else "Оставить заявку")
        return [WhatsAppButton(type="url", label=label, value=draft.destination_url)]
    return [WhatsAppButton(type="quick_reply", label="Learn more" if lang == "en" else "Подробнее")]


async def _generate_wa_carousel(ctx: AgentContext, draft: CampaignDraft, *, n: int = 3) -> AgentResult:
    """Assemble a WhatsApp Business creative for the chosen format: copy → cards.

    `carousel` builds up to `n` cards with images; `single` one card with an image;
    `text` one card with copy and no media.
    """
    draft.channel = "whatsapp"
    fmt = draft.whatsapp.format
    count = n if fmt == "carousel" else 1
    with_media = fmt != "text"
    variants = await creatives_tool.generate_creatives(**await _copy_context(ctx, draft))
    draft.message.variants = variants                      # keep the pool for the canvas
    cards: list[WhatsAppCard] = []
    for i, body in enumerate(variants[:count]):
        url = creative_gen.save_generated(
            fmt="whatsapp_card", media_type="image", headline=body, brand=draft.product, seed=i, lang=ctx.lang,
        ) if with_media else None
        cards.append(WhatsAppCard(
            media_type="image" if with_media else "none", media_url=url,
            media_source="generated" if with_media else None, body=body,
            buttons=_wa_default_buttons(draft, ctx.lang),
        ))
    draft.whatsapp.cards = cards
    await ctx.emit("tool_called", detail=f"generate_wa_creative({fmt}) → {len(cards)} card(s)")

    label = _WA_FORMAT_LABEL.get(fmt, "креатив")
    lines = [f"Собрал креатив для WhatsApp Business (**{label}**) — {len(cards)} карточк(а/и):\n"]
    for i, c in enumerate(cards):
        lines.append(f"{i + 1}. {c.body}")
    lines.append(
        "\nОтредактируйте на холсте (формат, текст, медиа, кнопки, число карточек) или перегенерируйте."
    )
    apply_forecast(draft)
    return _wrap(draft, "\n".join(lines), [
        ChatAction(id="generate_wa_carousel", label="Перегенерировать креатив", kind="default", payload={}),
        ChatAction(id="generate_creatives", label="Сгенерировать только тексты", kind="default", payload={}),
    ], substep="message")


async def _ensure_ad_text(ctx: AgentContext, draft: CampaignDraft) -> str:
    """Guarantee the draft has ad copy (generate a variant if empty)."""
    if draft.message.text:
        return draft.message.text
    if not draft.message.variants:
        draft.message.variants = await creatives_tool.generate_creatives(**await _copy_context(ctx, draft))
    draft.message.text = draft.message.variants[0] if draft.message.variants else \
        "Специальное предложение — подробности по ссылке."
    return draft.message.text


def _creative_actions(draft: CampaignDraft) -> list[ChatAction]:
    """Format picks + media generation buttons for the Meta creative step."""
    cr = draft.meta.creative
    actions = [
        ChatAction(id="generate_creative_image", label="Сгенерировать изображение",
                   kind="primary", payload={"media_type": "image"}),
        ChatAction(id="generate_creative_image", label="Сгенерировать видео",
                   kind="default", payload={"media_type": "video"}),
    ]
    for fmt in _available_formats(_effective_placements(draft)):
        if fmt == cr.format:
            continue
        actions.append(ChatAction(
            id="select_format", label=f"Формат: {_FORMAT_LABEL[fmt]}",
            kind="default", payload={"format": fmt},
        ))
    return actions


async def _generate_meta_creative(ctx: AgentContext, draft: CampaignDraft, *,
                                  media_type: str = "image", prompt: str | None = None) -> AgentResult:
    """Mock-generate a Meta creative (image/video) for the current format."""
    draft.channel = "meta"
    headline = await _ensure_ad_text(ctx, draft)
    cr = draft.meta.creative
    prompt = (prompt or cr.prompt or "").strip() or None
    image_text = prompt or headline
    cr.media_type = media_type  # type: ignore[assignment]
    cr.headline = headline
    cr.prompt = prompt
    cr.media_url = creative_gen.save_generated(
        fmt=cr.format, media_type=media_type, headline=image_text, brand=draft.product,
        seed=(abs(hash(prompt)) % 997 if prompt else len(draft.message.variants) + (1 if media_type == "video" else 0)),
    )
    cr.media_source = "generated"
    await ctx.emit("tool_called", detail=f"generate_creative → {media_type}/{cr.format}")

    kind = "видео" if media_type == "video" else "изображение"
    msg = (
        f"Готово: сгенерировал **{kind}** для формата «**{_FORMAT_LABEL[cr.format]}**».\n\n"
        f"Текст объявления: «{headline}».\n\n"
        f"Можно перегенерировать, сменить формат или загрузить своё медиа прямо на холсте."
    )
    apply_forecast(draft)
    return _wrap(draft, msg, _creative_actions(draft), substep="message")


async def _submit(ctx: AgentContext, draft: CampaignDraft) -> AgentResult:
    apply_forecast(draft)
    # Idempotency: a campaign is created exactly once, on the first submit.
    if draft.status == "submitted":
        return AgentResult(
            assistant_message=f"Кампания **«{draft.name}»** уже отправлена на модерацию.",
            actions=[], status="ok", metadata={"stage": "done"},
        )
    if not draft.is_ready():
        # Guardrail: never submit an incomplete draft — return to the missing step.
        draft.step = draft.current_step()
        return _respond_for_step(draft)
    if not draft.name:
        draft.name = await naming.generate_campaign_name(
            draft.product, draft.goal,
            channel=draft.channel, audience=draft.segments.matched_segment_name,
        )
    draft.status = "submitted"
    draft.step = "ready"
    if draft.channel == "whatsapp":
        draft.whatsapp.template_status = "pending"

    # Persist the campaign so it shows up in the Ad Campaigns list.
    campaign_id = await ctx.store.save_campaign(
        session_id=ctx.session_id, draft=draft.model_dump(mode="json"), status="moderation",
    )
    await ctx.store.set_campaign_id(session_id=ctx.session_id, campaign_id=campaign_id)
    await ctx.emit("run_completed", detail=f"campaign #{campaign_id} submitted for moderation")

    if draft.channel == "whatsapp":
        msg = (
            f"Кампания **«{draft.name}»** собрана. Шаблон карусели отправлен на согласование в Meta "
            f"(обычно до 24 ч). Рассылки и списания не произошло — это произойдёт "
            f"только после одобрения шаблона и вашего подтверждения.\n\n{_summary(draft)}"
        )
    else:
        msg = (
            f"Кампания **«{draft.name}»** собрана и отправлена на модерацию. "
            f"Списания и запуска не произошло — это произойдёт только после вашего подтверждения "
            f"и прохождения модерации.\n\n{_summary(draft)}"
        )
    return AgentResult(
        assistant_message=msg, actions=[], status="ok",
        metadata={"stage": "done", "campaign_id": campaign_id},
    )


# ── Step responses ─────────────────────────────────────────────────────────────

def _respond_for_step(draft: CampaignDraft) -> AgentResult:
    handler = {
        "brief": _ask_brief,
        "channel": _ask_channel,
        "segments": _ask_segments,
        "message": _ask_message,
        "cost": _ask_cost,
        "confirmation": _confirm,
    }.get(draft.step, _confirm)
    return handler(draft)


def _objective_actions(draft: CampaignDraft) -> list[ChatAction]:
    return [
        ChatAction(id="select_objective", label=_OBJECTIVE_LABEL[o], kind="primary", payload={"objective": o})
        for o in ("awareness", "traffic", "engagement", "leads", "sales")
    ]


def _ask_brief(draft: CampaignDraft) -> AgentResult:
    """First step: capture what's advertised + the campaign objective."""
    if draft.product:
        msg = (
            f"Рекламируем: **{draft.product}**. Какая **цель** кампании?\n\n"
            "Узнаваемость · Трафик · Вовлечённость · Лиды · Продажи — выберите ниже, "
            "и перейдём к каналу и аудитории."
        )
        return _wrap(draft, msg, _objective_actions(draft), substep="brief")
    msg = (
        "Давайте начнём с **брифа**. Что рекламируем — продукт или услуга? "
        "Например: «фитнес-клуб, первый месяц бесплатно». Заодно скажите цель "
        "(лиды, продажи, трафик…) — это поможет точнее подобрать аудиторию и креативы."
    )
    return _wrap(draft, msg, _objective_actions(draft), substep="brief")


def _wrap(draft: CampaignDraft, message: str, actions: list[ChatAction], *,
          status: str = "needs_input", stage: str = STAGE, substep: str | None = None) -> AgentResult:
    meta: dict[str, Any] = {"stage": stage, "step": draft.step}
    if substep:
        meta["substep"] = substep
    return AgentResult(
        assistant_message=message, actions=actions,
        status=status,  # type: ignore[arg-type]
        metadata=meta,
    )


def _ask_channel(draft: CampaignDraft) -> AgentResult:
    meta = CHANNELS["meta"]
    wa = CHANNELS["whatsapp"]
    msg = (
        f"{_intro_line(draft)}Начнём с **канала**. Где показываем рекламу?\n\n"
        f"- **SMS** — мгновенный контакт, {CHANNELS['sms'].base_price_per_message} ₽/сообщение.\n"
        f"- **Email** — для длинных сообщений, {CHANNELS['email'].base_price_per_message} ₽/сообщение.\n"
        f"- **WhatsApp Business** — карусель-рассылка через бота под аккаунтом оператора. "
        f"≈ {wa.base_price_per_message:.0f} ₽ за диалог; дальнейшая переписка с ботом — бесплатно.\n"
        f"- **Meta Ads** — Facebook, Instagram и WhatsApp. Ваша аудитория загружается как "
        f"Custom Audience (по хешам телефонов), оплата за показы (CPM ≈ {meta.avg_cpm:.0f} ₽)."
    )
    actions = [
        ChatAction(id="select_channel", label="SMS", kind="primary", payload={"channel": "sms"}),
        ChatAction(id="select_channel", label="Email", kind="primary", payload={"channel": "email"}),
        ChatAction(id="select_channel", label="WhatsApp Business", kind="primary", payload={"channel": "whatsapp"}),
        ChatAction(id="select_channel", label="Meta Ads", kind="primary", payload={"channel": "meta"}),
    ]
    return _wrap(draft, msg, actions)


def _ask_segments(draft: CampaignDraft) -> AgentResult:
    prefilled = _audience_hint(draft)
    hint = f" Пока ориентируюсь на: {prefilled}." if prefilled else ""

    if draft.channel == "whatsapp":
        ci = CHANNELS["whatsapp"]
        sender = "общий аккаунт оператора «AdConnect Promo»" if draft.whatsapp.sender_mode == "shared" \
            else (f"выделенный отправитель «{draft.whatsapp.sender_name}»" if draft.whatsapp.sender_name
                  else "выделенный отправитель")
        msg = (
            f"Канал: **{ci.label}**. Отправка идёт под {sender} — подключать свой "
            f"аккаунт не нужно. Теперь — **аудитория**.{hint}\n\n"
            f"Опишите, кого охватить (гео, возраст, интересы), либо я подберу сегмент абонентской базы. "
            f"Сообщения уйдут только подписчикам с WhatsApp (покрытие ≈ {ci.coverage * 100:.0f}% базы, opt-in)."
        )
    elif is_network_channel(draft.channel):
        ci = CHANNELS[draft.channel]
        geo = ", ".join(draft.segments.geography)
        geo_line = (
            f"Гео уже задано: **{geo}**. " if geo
            else "**В каком городе показываем рекламу?** Для локального бизнеса гео — самый важный таргетинг. "
        )
        msg = (
            f"Канал: **{ci.label}**. Теперь — **аудитория**.{hint}\n\n"
            f"{geo_line}Также можно задать возраст и интересы. Данные оператора подгружаются как "
            f"Custom Audience (совпадение ≈{ci.match_rate * 100:.0f}%), при желании расширю похожей аудиторией."
        )
    else:
        msg = (
            f"Канал: **{CHANNELS[draft.channel].label}**. Теперь — **аудитория**.{hint}\n\n"
            f"Опишите, кого хотим охватить (гео, возраст, интересы), либо я подберу сегмент "
            f"абонентской базы под вашу цель."
        )
    actions = [
        ChatAction(id="suggest_audience", label="Подобрать аудиторию за меня", kind="primary", payload={}),
        ChatAction(id="keep_audience", label="Продолжить с этой аудиторией", kind="default", payload={}),
    ]
    if is_network_channel(draft.channel):
        ll = draft.meta.lookalike
        actions.append(ChatAction(
            id="toggle_lookalike",
            label=("Выключить похожую аудиторию" if ll else "Расширить похожей аудиторией (lookalike)"),
            kind="default", payload={},
        ))
    return _wrap(draft, msg, actions)


_OBJECTIVE_RULES: list[tuple[str, str]] = [
    ("sales", r"продаж|купить|заказ|покупк|выручк|конверс"),
    ("leads", r"заявк|лид|регистрац|подписк на|запис"),
    ("awareness", r"узнаваем|охват|бренд"),
    ("engagement", r"вовлеч|подписчик|лайк|актив"),
]
_OBJECTIVE_LABEL = {
    "awareness": "Узнаваемость", "traffic": "Трафик", "engagement": "Вовлечённость",
    "leads": "Лиды", "sales": "Продажи",
}


def _infer_objective(goal: str | None) -> str:
    g = (goal or "").lower()
    for objective, pattern in _OBJECTIVE_RULES:
        if re.search(pattern, g):
            return objective
    return "traffic"


_DEMOGRAPHICS_LABEL = {"men": "мужчины", "women": "женщины"}


def _audience_hint(draft: CampaignDraft) -> str:
    seg = draft.segments
    parts = list(seg.geography) + list(seg.interests) + list(seg.age)
    if seg.demographics != "all":
        parts.append(_DEMOGRAPHICS_LABEL.get(seg.demographics, seg.demographics))
    return ", ".join(parts)


def _ask_message(draft: CampaignDraft) -> AgentResult:
    reach = f"{draft.audience_reach:,}".replace(",", " ")
    if draft.channel == "whatsapp":
        price_line = (
            f"достижимая аудитория ≈ **{reach}**, цена **{draft.price_per_message:.0f} ₽** за диалог "
            f"(открытие чата; дальнейшая переписка с ботом — бесплатно)"
        )
        fmt_label = _WA_FORMAT_LABEL.get(draft.whatsapp.format, "карусель")
        msg = (
            f"Аудитория готова: {price_line}.\n\n"
            f"Теперь **креатив**. Текущий формат — «**{fmt_label}**» (на холсте можно выбрать: "
            f"одно сообщение, карусель до 10 карточек, текст + кнопки). "
            f"Соберу тексты и картинки под вашу цель, либо отредактируйте всё на холсте."
        )
        actions = [
            ChatAction(id="generate_wa_carousel", label="Собрать креатив", kind="primary", payload={}),
            ChatAction(id="generate_creatives", label="Сгенерировать тексты", kind="default", payload={}),
        ]
        return _wrap(draft, msg, actions, substep="message")
    if is_network_channel(draft.channel):
        cr = draft.meta.creative
        price_line = f"охват аудитории ≈ **{reach}**, оплата за показы (CPM ≈ {draft.cpm:.0f} ₽)"
        formats = " · ".join(_FORMAT_LABEL[f] for f in _available_formats(_effective_placements(draft)))
        msg = (
            f"Аудитория готова: {price_line}.\n\n"
            f"Теперь **креатив**. Текущий формат — «**{_FORMAT_LABEL[cr.format]}**» "
            f"(доступны: {formats}). Сгенерирую текст и изображение/видео под вашу цель, "
            f"либо соберите всё на холсте — выбор формата, загрузка и генерация медиа доступны там же."
        )
        actions = [
            ChatAction(id="generate_creatives", label="Сгенерировать тексты", kind="primary", payload={}),
            *_creative_actions(draft),
            ChatAction(id="skip_creatives", label="Использовать типовой текст", kind="default", payload={}),
        ]
        return _wrap(draft, msg, actions, substep="message")

    price_line = f"охват ≈ **{reach}**, цена сообщения **{draft.price_per_message} ₽**"
    msg = (
        f"Аудитория готова: {price_line}.\n\n"
        f"Теперь **текст сообщения**. Пришлите свой вариант или я сгенерирую несколько под вашу цель."
    )
    actions = [
        ChatAction(id="generate_creatives", label="Сгенерировать креативы", kind="primary", payload={}),
        ChatAction(id="skip_creatives", label="Использовать типовой текст", kind="default", payload={}),
    ]
    return _wrap(draft, msg, actions)


def _ask_cost(draft: CampaignDraft) -> AgentResult:
    if draft.channel == "whatsapp":
        msg = (
            "Карусель готова. Теперь — **бюджет**.\n\n"
            f"Укажите бюджет в рублях или число диалогов. При цене **{draft.price_per_message:.0f} ₽** "
            f"за открытый диалог я посчитаю охват и стоимость. Переписка с ботом после открытия — бесплатно."
        )
    elif is_network_channel(draft.channel):
        msg = (
            "Объявление готово. Теперь — **бюджет**.\n\n"
            f"Укажите бюджет кампании в рублях. При CPM **{draft.cpm:.0f} ₽** я посчитаю "
            f"ожидаемое число показов."
        )
    else:
        msg = (
            "Сообщение готово. Теперь — **бюджет**.\n\n"
            f"Укажите бюджет в рублях или число сообщений. При цене **{draft.price_per_message} ₽** "
            f"за сообщение я посчитаю охват и стоимость."
        )
    return _wrap(draft, msg, [])


def _confirm(draft: CampaignDraft) -> AgentResult:
    if not draft.name:
        draft.name = naming.derive_name(draft.product, draft.goal)
    msg = (
        "Кампания собрана. Проверьте параметры и отправьте на модерацию — "
        "запуска и списания не произойдёт без вашего подтверждения.\n\n"
        f"{_summary(draft)}"
    )
    actions = [
        ChatAction(id="submit_campaign", label="Отправить на модерацию", kind="primary", payload={}),
        ChatAction(id="generate_creatives", label="Перегенерировать креатив", kind="default", payload={}),
    ]
    return _wrap(draft, msg, actions)


# ── Helpers ─────────────────────────────────────────────────────────────────────

def _intro_line(draft: CampaignDraft) -> str:
    return f"Собираю кампанию: «{draft.goal}». " if draft.goal else ""


def _summary(draft: CampaignDraft) -> str:
    seg = draft.segments
    reach = f"{draft.audience_reach:,}".replace(",", " ")
    network = is_network_channel(draft.channel)
    whatsapp = draft.channel == "whatsapp"
    if whatsapp:
        creative_row = f"- **Креатив**: {_WA_FORMAT_LABEL.get(draft.whatsapp.format, 'карусель')}"
    else:
        creative_row = f"- **{'Объявление' if network else 'Сообщение'}**: {draft.message.text or '—'}"
    rows = [
        f"- **Канал**: {CHANNELS[draft.channel].label if draft.channel else '—'}",
        f"- **Аудитория**: {seg.matched_segment_name or _audience_text(draft)}",
        f"- **Гео**: {', '.join(seg.geography) or 'Россия'}",
        f"- **Демография**: {seg.demographics}",
        f"- **Возраст**: {', '.join(seg.age) or '—'}",
        f"- **Интересы**: {', '.join(seg.interests) or '—'}",
        creative_row,
    ]
    if whatsapp:
        wa = draft.whatsapp
        sender = "AdConnect Promo (общий)" if wa.sender_mode == "shared" \
            else (wa.sender_name or "выделенный отправитель")
        rows += [
            f"- **Отправитель**: {sender}",
            f"- **Карточек**: {len(wa.cards)}",
            f"- **Автоответы бота**: {'включены' if wa.auto_reply_enabled else 'нет'}",
            f"- **Достижимая аудитория**: ≈ {reach}",
            f"- **Цена за диалог**: {draft.price_per_message:.0f} ₽",
            f"- **Бюджет**: {_budget_text(draft)}",
        ]
    elif network:
        impressions = f"{draft.estimated_impressions:,}".replace(",", " ")
        placement_labels = {b.platform: b.label for b in draft.platform_breakdown}
        placements = ", ".join(placement_labels.get(p, p) for p in draft.meta.placements) or "Facebook, Instagram"
        split = " · ".join(
            f"{b.label} {b.impressions:,}".replace(",", " ") for b in draft.platform_breakdown
        )
        rows += [
            f"- **Цель**: {_OBJECTIVE_LABEL.get(draft.meta.objective, draft.meta.objective)}",
            f"- **Плейсменты**: {placements}",
            f"- **Похожая аудитория (lookalike)**: {'да' if draft.meta.lookalike else 'нет'}",
            f"- **Аудитория (Custom Audience)**: ≈ {reach}",
            f"- **CPM**: {draft.cpm:.0f} ₽",
            f"- **Ожидаемые показы**: ≈ {impressions}",
        ]
        if split:
            rows.append(f"- **По платформам**: {split}")
        rows.append(f"- **Бюджет**: {_budget_text(draft)}")
    else:
        rows += [
            f"- **Охват**: ≈ {reach}",
            f"- **Цена сообщения**: {draft.price_per_message} ₽",
            f"- **Бюджет**: {_budget_text(draft)}",
        ]
    return "\n".join(rows)


def _audience_text(draft: CampaignDraft) -> str:
    parts = list(draft.segments.interests) + list(draft.segments.age)
    return ", ".join(parts) if parts else "широкая аудитория"


def _budget_text(draft: CampaignDraft) -> str:
    cost = draft.cost
    if cost.budget is not None:
        return f"{cost.budget:,.0f} ₽".replace(",", " ")
    if cost.messages_count:
        msgs = f"{cost.messages_count:,}".replace(",", " ")
        est = f"{draft.estimated_cost:,.0f}".replace(",", " ")
        return f"{msgs} сообщений ≈ {est} ₽"
    return "—"


# ── Draft persistence ───────────────────────────────────────────────────────────

def _load_draft(ctx: AgentContext) -> CampaignDraft:
    artifact = ctx.latest_artifact("campaign_draft")
    if artifact and isinstance(artifact.get("content"), dict):
        try:
            return CampaignDraft.model_validate(artifact["content"])
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("failed to load campaign_draft, starting fresh: %s", exc)
    return CampaignDraft()


async def _persist(ctx: AgentContext, draft: CampaignDraft) -> dict[str, Any]:
    content = draft.model_dump(mode="json")
    art_id = await ctx.store.save_artifact(
        session_id=ctx.session_id,
        artifact_type="campaign_draft",
        content_json=content,
        source_run_id=ctx.run_id,
    )
    return {"id": art_id, "type": "campaign_draft", "content": content}
