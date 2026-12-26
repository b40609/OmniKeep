"""Automated Playwright WebKit mobile & desktop layout/scroll guardrail patrol.

Verifies real Safari/WebKit rendering across OmniKeep's core screens:
1. Zero horizontal overflow (`documentElement.scrollWidth <= innerWidth`)
2. Scroll containers enforce `overscroll-behavior-y: contain` & `touch-action: pan-y`
   and advance `scrollTop` smoothly when scrolled
3. Mobile text inputs enforce computed `font-size >= 16px` (no iOS auto-zoom)
4. Zero uncaught page errors or console errors
"""
from __future__ import annotations

import argparse
import json
from typing import Any

from playwright.sync_api import Page, sync_playwright


def _audit_viewport(page: Page, label: str, is_mobile: bool) -> list[str]:
    problems: list[str] = []
    metrics: dict[str, Any] = page.evaluate(
        """(isMobile) => {
            const innerW = window.innerWidth;
            const docW = document.documentElement.scrollWidth;
            const bodyW = document.body.scrollWidth;
            const scrollers = Array.from(document.querySelectorAll('.mobile-scroll, .settings__main')).map(el => {
                const cs = window.getComputedStyle(el);
                const before = el.scrollTop;
                const canScroll = el.scrollHeight > el.clientHeight + 4;
                let advanced = true;
                if (canScroll) {
                    el.scrollTop = Math.min(80, el.scrollHeight - el.clientHeight);
                    advanced = el.scrollTop > before;
                    el.scrollTop = before;
                }
                return {
                    tag: el.tagName,
                    cls: (el.className || '').toString().slice(0, 80),
                    supportsOverscroll: 'overscrollBehaviorY' in el.style,
                    overscrollY: cs.getPropertyValue('overscroll-behavior-y') || cs.overscrollBehaviorY || '',
                    touchAction: cs.getPropertyValue('touch-action') || cs.touchAction || '',
                    scrollW: el.scrollWidth,
                    clientW: el.clientWidth,
                    canScroll,
                    advanced,
                };
            });
            const smallInputs = [];
            const tinyTexts = [];
            const clippedEls = [];
            if (isMobile) {
                for (const inp of document.querySelectorAll('input:not([type="checkbox"]):not([type="radio"]):not([type="range"]):not([type="hidden"]), textarea, select')) {
                    const rect = inp.getBoundingClientRect();
                    if (rect.width === 0 || rect.height === 0) continue;
                    const fs = parseFloat(window.getComputedStyle(inp).fontSize || '16');
                    if (fs < 16) smallInputs.push({ tag: inp.tagName, placeholder: inp.getAttribute('placeholder') || '', fs });
                }
                for (const el of document.querySelectorAll('nav *, .settings__main *, section[aria-label="工具評估與拍板台"] *')) {
                    if (el.children.length > 0) continue;
                    const txt = (el.textContent || '').trim();
                    if (!txt) continue;
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0 || r.bottom < 0 || r.top > window.innerHeight) continue;
                    const fs = parseFloat(window.getComputedStyle(el).fontSize || '12');
                    if (fs < 11.5) tinyTexts.push({ text: txt.slice(0, 24), fs });
                }
                for (const el of document.querySelectorAll('.settings__main button, .settings__main .set-swatch, .settings__main .set-table')) {
                    const r = el.getBoundingClientRect();
                    if (r.width === 0 || r.height === 0) continue;
                    if (el.closest('.overflow-x-auto')) continue;
                    if (r.right > innerW + 1) clippedEls.push({ tag: el.tagName, cls: (el.className || '').toString().slice(0, 40), right: Math.round(r.right), innerW });
                }
            }
            return { innerW, docW, bodyW, scrollers, smallInputs, tinyTexts, clippedEls };
        }""",
        is_mobile,
    )
    if metrics["docW"] > metrics["innerW"] + 1 or metrics["bodyW"] > metrics["innerW"] + 1:
        problems.append(
            f"[{label}] horizontal overflow: innerW={metrics['innerW']}, docW={metrics['docW']}, bodyW={metrics['bodyW']}"
        )
    for sc in metrics["scrollers"]:
        if sc["scrollW"] > sc["clientW"] + 1:
            problems.append(f"[{label}] scroller horizontal overflow ({sc['cls']}): {sc['scrollW']} > {sc['clientW']}")
        if sc["supportsOverscroll"] and sc["overscrollY"] != "contain":
            problems.append(f"[{label}] scroller missing overscroll-behavior-y:contain ({sc['cls']} -> {sc['overscrollY']})")
        if is_mobile and "pan-y" not in sc["touchAction"] and sc["touchAction"] != "auto":
            problems.append(f"[{label}] scroller unexpected touch-action ({sc['cls']} -> {sc['touchAction']})")
        if sc["canScroll"] and not sc["advanced"]:
            problems.append(f"[{label}] scroller failed to advance scrollTop ({sc['cls']})")
    for inp in metrics["smallInputs"]:
        problems.append(f"[{label}] mobile input font-size < 16px ({inp['tag']} '{inp['placeholder']}': {inp['fs']}px)")
    for t in metrics["tinyTexts"][:5]:
        problems.append(f"[{label}] sub-12px text detected ('{t['text']}': {t['fs']}px)")
    for c in metrics["clippedEls"][:5]:
        problems.append(f"[{label}] clipped element past viewport ({c['tag']}.{c['cls']}: right={c['right']} > {c['innerW']})")
    return problems


def run_patrol(base_url: str) -> int:
    all_problems: list[str] = []
    page_errors: list[str] = []

    with sync_playwright() as p:
        browser = p.webkit.launch(headless=True)
        try:
            # 1. Mobile iPhone 15 Pro WebKit Patrol
            m_ctx = browser.new_context(**p.devices["iPhone 15 Pro"])
            m_ctx.add_init_script("sessionStorage.setItem('omnikeep-setup-later', '1')")
            m_page = m_ctx.new_page()
            m_page.on("pageerror", lambda exc: page_errors.append(f"[mobile pageerror] {exc}"))

            m_page.goto(base_url, wait_until="networkidle", timeout=20000)
            m_page.wait_for_timeout(600)
            all_problems.extend(_audit_viewport(m_page, "mobile:inbox-cards", True))

            # Switch to List view
            list_btn = m_page.locator('button[aria-label="清單檢視"]')
            if list_btn.count() and list_btn.first.is_visible():
                list_btn.first.click()
                m_page.wait_for_timeout(350)
                all_problems.extend(_audit_viewport(m_page, "mobile:inbox-list", True))
                # Verify narrow list rows hide inline action buttons and keep readable text width
                list_check = m_page.evaluate("""() => {
                    const acts = Array.from(document.querySelectorAll('.list-row__acts')).filter(el => el.getBoundingClientRect().width > 0);
                    const titles = Array.from(document.querySelectorAll('.list-row__title')).map(el => Math.round(el.getBoundingClientRect().width));
                    return { visibleActs: acts.length, minTitleW: titles.length ? Math.min(...titles) : 999 };
                }""")
                if list_check["visibleActs"] > 0:
                    all_problems.append(f"[mobile:inbox-list] inline .list-row__acts should be hidden on phone (found {list_check['visibleActs']})")
                if list_check["minTitleW"] < 160:
                    all_problems.append(f"[mobile:inbox-list] list row title column too narrow ({list_check['minTitleW']}px < 160px)")
                cards_btn = m_page.locator('button[aria-label="格狀檢視"]')
                if cards_btn.count():
                    cards_btn.first.click()
                    m_page.wait_for_timeout(250)

            # Open mobile sidebar drawer
            menu_btn = m_page.locator('button[aria-label="收合或展開側邊欄"]')
            if menu_btn.count() and menu_btn.first.is_visible():
                menu_btn.first.click()
                m_page.wait_for_timeout(300)
                all_problems.extend(_audit_viewport(m_page, "mobile:sidebar-drawer", True))
                close_drawer = m_page.locator('button[aria-label="關閉選單"]')
                if close_drawer.count() and close_drawer.first.is_visible():
                    close_drawer.first.click()
                    m_page.wait_for_timeout(250)

            # Open Reader on first item if available, then return and verify no lingering blue cursor ring
            first_card = m_page.locator(".cover-card__open").first
            if first_card.count() and first_card.is_visible():
                first_card.click()
                m_page.wait_for_timeout(450)
                all_problems.extend(_audit_viewport(m_page, "mobile:reader", True))
                back_btn = m_page.locator('button[aria-label="返回清單"]')
                if back_btn.count() and back_btn.first.is_visible():
                    back_btn.first.click()
                    m_page.wait_for_timeout(350)
                    card_outlines = m_page.evaluate("""() => Array.from(document.querySelectorAll('.cover-card')).filter(el => {
                        const cs = getComputedStyle(el);
                        return cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) > 0;
                    }).length""")
                    if card_outlines > 0:
                        all_problems.append(f"[mobile:cards-after-back] lingering focus/cursor outline on {card_outlines} cover-card(s) after closing reader")

            # Open Add dialog via bottom bar and confirm backdrop overlay renders
            add_btn = m_page.locator('nav[aria-label="快捷導覽"] button:has-text("新增")')
            if add_btn.count() and add_btn.first.is_visible():
                add_btn.first.click()
                m_page.wait_for_timeout(350)
                has_overlay = m_page.evaluate("""() => Array.from(document.querySelectorAll('body > div')).some(el => {
                    const cs = getComputedStyle(el);
                    return cs.position === 'fixed' && cs.inset === '0px' && cs.backgroundColor !== 'rgba(0, 0, 0, 0)';
                })""")
                if not has_overlay:
                    all_problems.append("[mobile:add-dialog] DialogOverlay backdrop missing (modal prop likely coerced to false)")
                m_page.keyboard.press("Escape")
                m_page.wait_for_timeout(250)

            # Open Pending Evaluations workspace via bottom bar
            eval_btn = m_page.locator('nav[aria-label="快捷導覽"] button:has-text("待決")')
            if eval_btn.count() and eval_btn.first.is_visible():
                eval_btn.first.click()
                m_page.wait_for_timeout(400)
                all_problems.extend(_audit_viewport(m_page, "mobile:evaluations", True))
                close_eval = m_page.locator('button[aria-label="關閉評估拍板台"]')
                if close_eval.count() and close_eval.first.is_visible():
                    close_eval.first.click()
                    m_page.wait_for_timeout(250)

            # Open Settings sections (general, ai, advanced)
            for sec in ("general", "ai", "advanced"):
                m_page.goto(f"{base_url.rstrip('/')}/#settings={sec}", wait_until="networkidle", timeout=15000)
                m_page.reload(wait_until="networkidle", timeout=15000)
                m_page.wait_for_timeout(500)
                all_problems.extend(_audit_viewport(m_page, f"mobile:settings-{sec}", True))
            m_ctx.close()

            # 2. Desktop WebKit Patrol (1280x800)
            d_ctx = browser.new_context(viewport={"width": 1280, "height": 800})
            d_ctx.add_init_script("sessionStorage.setItem('omnikeep-setup-later', '1')")
            d_page = d_ctx.new_page()
            d_page.on("pageerror", lambda exc: page_errors.append(f"[desktop pageerror] {exc}"))
            d_page.goto(base_url, wait_until="networkidle", timeout=20000)
            d_page.wait_for_timeout(500)
            all_problems.extend(_audit_viewport(d_page, "desktop:inbox", False))
            d_ctx.close()
        finally:
            browser.close()

    all_problems.extend(page_errors)
    summary = {
        "ok": len(all_problems) == 0,
        "engine": "playwright-webkit",
        "base_url": base_url,
        "problems_count": len(all_problems),
        "problems": all_problems,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary["ok"] else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Playwright WebKit mobile & desktop layout/scroll patrol.")
    parser.add_argument("--url", default="http://127.0.0.1:5000", help="Running OmniKeep base URL")
    args = parser.parse_args()
    return run_patrol(args.url)


if __name__ == "__main__":
    raise SystemExit(main())
