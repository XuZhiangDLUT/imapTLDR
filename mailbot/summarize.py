from .imap_client import (
    connect,
    search_unseen_without_prefix,
    fetch_raw,
    parse_message,
    build_email,
    append_unseen,
    mark_seen,
    pick_html_or_text,
)
import logging
from datetime import datetime
from pathlib import Path
from premailer import transform as inline_css
from .jobs import (
    _save_summary_payload,
    deepseek_summarize,
    _get_llm_task_config,
    _build_openai_for_task,
    _summary_paper_link_renderer,
)
from .utils import rough_token_count

logger = logging.getLogger("mailbot")


def summarize_once(cfg: dict, folder: str | None = None, batch: int = 5):
    imap = cfg["imap"]
    folder = folder or imap.get("folder", "INBOX")
    exclude = [cfg.get("prefix", {}).get("translate", "[机器翻译]"), cfg.get("prefix", {}).get("summarize", "[机器总结]"), "[机器重整]"]
    sum_cfg = cfg.get("summarize", {})
    save_summary_json = bool(sum_cfg.get("save_summary_json", True))
    client = connect(imap["server"], imap["email"], imap["password"], port=imap.get("port", 993), ssl=True)

    try:
        uids = search_unseen_without_prefix(
            client,
            folder,
            exclude_prefixes=exclude,
            exclude_auto_generated=True,
            robust=True,
            fetch_chunk=int(sum_cfg.get('unseen_fetch_chunk', 500)),
        )
        logger.info(f"Summarize once: scanning folder {folder}, UNSEEN={len(uids)} (robust, auto-generated excluded)")
        # client-side filter to avoid non-ASCII SEARCH
        filtered = []
        for uid in uids:
            raw = fetch_raw(client, uid)
            msg = parse_message(raw)
            sub = str(msg.get("Subject", ""))
            if any(p in sub for p in exclude):
                continue
            logger.info(f"Detected subject (summarize once): {sub} (uid={uid})")
            filtered.append((uid, msg))
            if len(filtered) >= batch:
                break

        # 一次性「手动触发总结」任务使用独立的 LLM 任务配置
        task = _get_llm_task_config(
            cfg,
            "summarize_once",
            default_provider="siliconflow",
            default_model="deepseek-ai/DeepSeek-V3.2-Exp",
            global_timeout_key="summarize_timeout_seconds",
            default_timeout=15.0,
            default_enable_thinking=True,
            default_thinking_budget=4096,
            default_expect_json=True,
            default_prompt_file="Prompt.txt",
        )
        timeout = float(task["timeout_seconds"] or 15.0)
        provider_kind = task["provider"]
        model = task["model"]
        enable_thinking = bool(task["enable_thinking"])
        thinking_budget = int(task["thinking_budget"])
        reasoning_effort = task.get("reasoning_effort")
        use_mock = bool(task["mock"])
        render_final_cards = _summary_paper_link_renderer(cfg, use_mock=use_mock)
        prompt_path = Path(task.get("prompt_file") or "Prompt.txt")
        prompt = prompt_path.read_text(encoding="utf-8") if prompt_path.exists() else "Summarize in Chinese."
        cli = _build_openai_for_task(task)

        # 手动一次性总结的兜底模型配置（与 summarize_job 保持一致）
        fallback_task = _get_llm_task_config(
            cfg,
            "summarize_fallback",
            default_provider=provider_kind,
            default_model="",
            global_timeout_key="summarize_timeout_seconds",
            default_timeout=timeout,
            default_enable_thinking=True,
            default_thinking_budget=8192,
            default_expect_json=bool(task.get("expect_json", True)),
            default_prompt_file=task.get("prompt_file") or "Prompt.txt",
        )
        fallback_model = fallback_task["model"]
        fallback_enable_thinking = bool(fallback_task["enable_thinking"])
        fallback_thinking_budget = int(fallback_task["thinking_budget"])
        fallback_reasoning_effort = fallback_task.get("reasoning_effort")
        fallback_timeout = float(fallback_task["timeout_seconds"] or timeout)
        fallback_cli = None
        if fallback_model and not use_mock:
            try:
                fallback_cli = _build_openai_for_task(fallback_task)
            except ValueError:
                # 兜底任务若缺少凭据，回退到主客户端 + 兜底模型名
                fallback_cli = cli

        if not use_mock:
            logger.info(
                f"Summarize-once LLM configured: provider={provider_kind}, model={model}, "
                f"enable_thinking={enable_thinking}, thinking_budget={thinking_budget}, "
                f"reasoning_effort={reasoning_effort or '(none)'}, "
                f"fallback_model={fallback_model or '(none)'}"
            )
        else:
            logger.info("Summarize-once LLM configured: mock mode enabled (no external LLM calls)")

        # create a run file early with meta
        run_start = datetime.now()
        run_ts = run_start.strftime('%Y%m%d-%H%M%S')
        run_path = (Path(__file__).resolve().parents[1] / 'data' / f'summarize-{run_ts}.json') if save_summary_json else None
        meta = {
            "mode": "once",
            "folder": folder,
            "batch": int(batch),
             # record which backend is actually used (deepseek / gemini)
            "provider": provider_kind,
            "model": model,
            "enable_thinking": bool(enable_thinking),
            "thinking_budget": int(thinking_budget),
            "reasoning_effort": reasoning_effort,
            "stream": bool(task.get("stream", False)),
            "mock": bool(use_mock),
            "start_time": run_start.isoformat(timespec='seconds'),
            "run_id": run_ts,
            "entries_written": 0,
        }
        def _maybe_save(entries: list[dict]):
            if save_summary_json and run_path:
                _save_summary_payload(entries, path=run_path, meta=meta)

        _maybe_save([])

        if not filtered:
            meta["end_time"] = datetime.now().isoformat(timespec='seconds')
            _maybe_save([])
            return None

        items = []
        submitted_entries: list[dict] = []
        for idx_pair, (uid, msg) in enumerate(filtered, start=1):
            sub = str(msg.get("Subject", ""))
            logger.info(f"Processing subject (summarize once): {sub} (uid={uid})")
            html, text = pick_html_or_text(msg)
            plain = text or (html or "")
            if not plain:
                mark_seen(client, folder, uid)
                continue
            total_chars = len(plain)
            total_tokens = rough_token_count(plain)
            snippet = plain[:4000]
            sn_chars = len(snippet)
            sn_tokens = rough_token_count(snippet)
            logger.info(f"Summarize-once plan: total chars={total_chars}, ~tokens={total_tokens} → snippet chars={sn_chars}, ~tokens={sn_tokens}")
            # call model and record outputs
            meta_extra: dict = {}
            used_fallback = False
            used_model = model
            used_enable_thinking = enable_thinking
            used_thinking_budget = thinking_budget
            used_reasoning_effort = reasoning_effort

            if use_mock:
                # mock 模式仅使用本地模拟摘要
                summ, thinking, meta_extra = ("- mock summary", "", {})
            else:
                # 主模型共有 main_attempts 次调用机会，失败后先重试再考虑兜底
                main_attempts = max(1, int(cfg.get('summarize', {}).get('main_attempts', 2)))
                for main_attempt in range(1, main_attempts + 1):
                    summ, thinking, meta_extra = deepseek_summarize(
                        cli,
                        model,
                        prompt,
                        snippet,
                        enable_thinking,
                        thinking_budget,
                        timeout=timeout,
                        expect_json=bool(task.get("expect_json", True)),
                        provider=provider_kind,
                        stream=bool(task.get("stream", False)),
                        reasoning_effort=reasoning_effort,
                        max_output_tokens=task["max_output_tokens"],
                        use_responses_api=task["use_responses_api"],
                    )
                    if summ != "(summary timeout or error)":
                        break
                    if main_attempt < main_attempts:
                        logger.warning(
                            f"Summarize-once 主模型失败，重试 {main_attempt + 1}/{main_attempts}"
                        )

                # 主模型失败时，尝试 summarize_fallback
                if summ == "(summary timeout or error)" and fallback_model and fallback_cli is not None:
                    logger.warning(f"Summarize-once 主模型失败，尝试兜底模型: {fallback_model}")
                    fsumm, fthinking, fmeta = deepseek_summarize(
                        fallback_cli,
                        fallback_model,
                        prompt,
                        snippet,
                        fallback_enable_thinking,
                        fallback_thinking_budget,
                        timeout=fallback_timeout,
                        expect_json=bool(fallback_task.get("expect_json", task.get("expect_json", True))),
                        provider=str(fallback_task.get("provider") or provider_kind),
                        stream=bool(fallback_task.get("stream", False)),
                        reasoning_effort=fallback_reasoning_effort,
                    )
                    if fsumm != "(summary timeout or error)":
                        summ, thinking, meta_extra = fsumm, fthinking, (fmeta or {})
                        used_fallback = True
                        used_model = fallback_model
                        used_enable_thinking = fallback_enable_thinking
                        used_thinking_budget = fallback_thinking_budget
                        used_reasoning_effort = fallback_reasoning_effort
                        logger.info("Summarize-once 兜底模型总结成功")

            try:
                import json as _json

                parsed = _json.loads(summ)
            except Exception:
                parsed = None
            # record single-chunk payload for summarize_once
            entry: dict = {
                "job": "summarize_once",
                "folder": folder,
                "uid": uid,
                "subject": sub,
                "chunk_index": 1,
                "chunk_total": 1,
                "text": snippet,
                "chars": sn_chars,
                "approx_tokens": sn_tokens,
                "prompt": prompt,
                "model": used_model,
                "enable_thinking": bool(used_enable_thinking),
                "thinking_budget": int(used_thinking_budget),
                "reasoning_effort": used_reasoning_effort,
                "used_fallback": bool(used_fallback),
                "thinking": thinking,
                "answer": summ,
                "when": datetime.now().isoformat(timespec='seconds'),
                "mock": bool(use_mock),
            }
            if meta_extra:
                usage = meta_extra.get("usage")
                if usage is not None:
                    entry["usage"] = usage
                for key in ("prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens", "completion_id"):
                    if key in meta_extra and meta_extra[key] is not None:
                        entry[key] = meta_extra[key]
            submitted_entries.append(entry)
            # prefer JSON → render cards; else keep raw summary
            if isinstance(parsed, dict) and isinstance(parsed.get("articles"), list):
                cards = [a for a in parsed["articles"][:12] if isinstance(a, dict)]
                rendered = render_final_cards(cards, html)
                if not rendered:
                    # 当没有任何相关文章时，优先展示模型给出的原因说明
                    reason = (parsed.get("no_match_reason") or "").strip() if isinstance(parsed, dict) else ""
                    if reason:
                        rendered = f"<div style=\"color:#888;\">{reason}</div>"
                    else:
                        rendered = "<div style=\"color:#888;\">本次 Alert 中的论文与当前研究方向相关性较低，未推荐具体文章。</div>"
                items.append((msg, rendered))
            else:
                items.append((msg, summ))
            # checkpoint after each item
            meta["entries_written"] = len(submitted_entries)
            meta["last_update"] = datetime.now().isoformat(timespec='seconds')
            _maybe_save(submitted_entries)
        if not items:
            meta["end_time"] = datetime.now().isoformat(timespec='seconds')
            _maybe_save(submitted_entries)
            return None

        def _bullets(text: str) -> str:
            lines = [l.strip() for l in (text or '').splitlines()]
            lis = []
            for l in lines:
                if not l:
                    continue
                if l.startswith(('- ', '• ', '* ')):
                    l = l[2:].strip()
                lis.append(f"<li>{l}</li>")
            return "<ul style=\"margin:0; padding-left:18px;\">" + "".join(lis) + "</ul>"

        now = datetime.now().strftime('%Y-%m-%d %H:%M')
        def _looks_like_html(s: str) -> bool:
            if not s:
                return False
            s = s.strip()
            return s.startswith('<') and ('</' in s or '/>' in s)

        cards = []
        for m, summ in items:
            subj = str(m.get('Subject','') or '')
            body = (summ if _looks_like_html(summ) else _bullets(summ)) if summ else "<div style=\"color:#888;\">(empty)</div>"
            cards.append(
                f"""
                <li style=\"margin-bottom:14px;\">
                  <div style=\"font-weight:600; margin-bottom:6px;\">{subj}</div>
                  {body}
                </li>
                """
            )
        body_html = f"""
        <html>
          <body>
            <div style=\"max-width:760px;margin:0 auto;font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#1f2937;\">
              <div style=\"background:#f3f4f6;border:1px solid #e5e7eb;border-radius:8px;padding:12px 16px;margin:12px 0;\">
                <div style=\"font-size:16px;font-weight:600;\">机器总结 · {folder}</div>
                <div style=\"font-size:12px;color:#6b7280;\">生成时间：{now}</div>
              </div>
              <ol style=\"margin:0;padding-left:20px;\">{''.join(cards)}</ol>
              <div style=\"margin-top:12px;font-size:12px;color:#9ca3af;\">自动生成 · 如有误请忽略</div>
            </div>
          </body>
        </html>
        """
        body_html = inline_css(body_html)
        out = build_email(
            subject=f"[机器总结] {len(items)} 封邮件汇总",
            from_addr=imap["email"],
            to_addr=imap["email"],
            html=body_html,
            text=None,
        )
        append_unseen(client, folder, out)
        logger.info(f"Appended summary (once): [机器总结] {len(items)} 封邮件汇总")
        for uid in uids:
            mark_seen(client, folder, uid)
        # persist submitted payloads for this run
        meta["end_time"] = datetime.now().isoformat(timespec='seconds')
        _maybe_save(submitted_entries)
        return len(items)
    finally:
        try:
            client.logout()
        except Exception:
            pass
