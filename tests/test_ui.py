"""Exercise the Windows app with the same local Edge installation used for covers."""
import csv
import hashlib
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

from server import App, ROOT

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sys.platform == "win32" and sync_playwright, "Requires Playwright + Microsoft Edge")
class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        if (ROOT / "examples").is_dir():
            shutil.copytree(ROOT / "examples", self.root / "examples")
            if (ROOT / "previews").is_dir():
                for html in (self.root / "examples/entries").glob("*.html"):
                    cover = ROOT / "previews" / (hashlib.sha256(html.read_bytes()).hexdigest() + "-1x.png")
                    if cover.exists():
                        (self.root / "previews").mkdir(exist_ok=True)
                        shutil.copy(cover, self.root / "previews")
        self.app = self.enterContext(App(root=self.root))
        self.service = threading.Thread(target=self.app.serve_forever, args=(0.05,), daemon=True)
        self.service.start()
        self.addCleanup(self.service.join, 3)
        self.addCleanup(self.app.shutdown)
        engine = self.enterContext(sync_playwright())
        browser = self.enterContext(engine.chromium.launch(channel="msedge", chromium_sandbox=True))
        self.page = browser.new_page(viewport={"width": 1350, "height": 850})
        self.page.set_default_timeout(6500)
        self.errors = []
        self.page.on("pageerror", lambda err: self.errors.append(str(err)))

    def test_daily_header_and_two_complete_rows(self):
        daily, _ = self.app.daily()
        (self.root / "测试题.txt").write_text("本地界面测试", encoding="utf-8")
        for i in range(6):
            (daily.entries / f"sample-{i}.html").write_text("<h1>Sample</h1>", encoding="utf-8")
        page = self.page
        page.goto(self.app.origin)
        expect(page.locator("#board article")).to_have_count(6)
        expect(page.locator("#board .work-time").first).to_contain_text("约")
        expect(page.locator("#board .work-time").first).to_contain_text("生成")
        expect(page.locator("#board article [data-do=deleteWork]")).to_have_count(6)
        expect(page.locator("#board .cover img.ready")).to_have_count(6, timeout=24000)
        expect(page.locator(".headline h1")).to_have_text("今日作品")
        notice = page.locator(".headline #dailySummary")
        expect(notice).to_be_visible()
        for width, height in ((1698, 936), (1600, 1101), (1366, 900), (1280, 720), (1024, 768), (981, 820)):
            with self.subTest(width=width, height=height):
                page.set_viewport_size({"width": width, "height": height})
                sizes = page.evaluate("""() => {
                    const box = selector => document.querySelector(selector).getBoundingClientRect();
                    const title = box("h1"), note = box("#dailySummary"), progress = box(".progress");
                    const cards = [...document.querySelectorAll("#board article")].map(c => c.getBoundingClientRect());
                    return {
                        inline: title.right < note.left && note.right < progress.left &&
                            note.top <= progress.top && note.bottom >= progress.bottom,
                        rows: new Set(cards.map(c => c.top)).size,
                        bottom: cards.at(-1).bottom,
                        clear: cards.at(-1).right < box(".floating").left,
                        fits: document.documentElement.scrollWidth <= innerWidth &&
                              document.documentElement.scrollHeight <= innerHeight
                    };
                }""")
                self.assertTrue(sizes["inline"])
                self.assertEqual(sizes["rows"], 2)
                self.assertLessEqual(sizes["bottom"], height)
                self.assertTrue(sizes["clear"])
                self.assertTrue(sizes["fits"])
        notice.get_by_role("button", name="查看测试记录").click()
        expect(page.locator("#dailyPanel")).to_be_visible()
        page.keyboard.press("Escape")
        for width in (768, 375, 320):
            page.set_viewport_size({"width": width, "height": 780})
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
            self.assertTrue(notice.evaluate("""el => el.getBoundingClientRect().top >=
                                               document.querySelector("h1").getBoundingClientRect().bottom"""))
        self.assertEqual(self.errors, [])

    def test_work_time_in_grid_list_and_preview(self):
        daily, _ = self.app.daily()
        stamp = datetime.now().astimezone().replace(hour=0, minute=7, second=9, microsecond=0)
        meta = dict(model="Model", channel="Studio", generated_at=stamp.isoformat(), generation_seconds=18.5)
        (daily.entries / "timed.html").write_text(
            '<script id="bench-meta" type="application/json">' + json.dumps(meta) + '</script><p>Test</p>',
            encoding="utf-8")
        page = self.page
        page.goto(self.app.origin)
        q = page.locator
        for width in (1350, 320):
            page.set_viewport_size({"width": width, "height": 850})
            for view in ("grid", "list"):
                q("[data-view=" + view + "]").click()
                info = q("#board .work-time")
                expect(info).to_be_visible()
                expect(info.locator("time")).to_have_text("生成 00:07:09")
                expect(info).to_contain_text("18.5 秒")
                self.assertTrue(info.evaluate("""el => {
                    const box = el.getBoundingClientRect(), card = el.closest('article').getBoundingClientRect();
                    return box.left >= card.left && box.right <= card.right && el.scrollWidth <= el.clientWidth;
                }"""))
        q(".cover").click()
        expect(q("aside .work-time time")).to_have_text("生成时间 " + stamp.strftime("%Y-%m-%d %H:%M:%S"))
        expect(q("aside .work-time")).to_contain_text("耗时 18.5 秒")
        self.assertEqual(self.errors, [])

    def test_review_flow(self):
        page = self.page
        q = page.locator
        page.goto(self.app.origin)
        if self.app.demo:
            expect(q(".mode")).to_be_visible()
            expect(q("#board [data-do=deleteWork]")).to_have_count(0)
            q(".mode").click()
        expect(q("#message h2")).to_have_text("还没有收录作品")
        q("#message [data-do=guide]").click()
        expect(q("#pop pre")).to_contain_text('id="bench-meta"')
        page.keyboard.press("Escape")
        q("header [data-do=add]").click()
        example = (ROOT / "AI_Bench 使用手册.md").read_text(encoding="utf-8").split("```html")[1].split("```")[0]
        q("#files").set_input_files([
            {"name": "ABC_练习.html", "mimeType": "text/html", "buffer": example.encode()},
            {"name": "other.html", "mimeType": "text/html", "buffer": b"<h2>Example</h2>"},
        ])
        expect(q("#board article")).to_have_count(2)
        expect(q(".mode")).to_be_hidden()
        card = q('article[aria-label="计数器-v1"]')
        expect(card.locator(".work-time")).to_contain_text("修改")
        expect(card.locator(".cover img")).to_have_class("ready", timeout=24000)
        card.locator(".cover").click()
        expect(q("aside .work-time")).to_contain_text("文件修改时间")
        # Headless screenshots bypass the Windows display overlay, so also
        # check that the live preview keeps its compositing workaround.
        expect(q("#stage")).to_have_css("filter", "opacity(1)")
        counter = page.frame_locator("#stage iframe")
        deadline = time.monotonic() + 12
        while not counter.locator("#add").evaluate("e => e.onclick !== null") and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertTrue(counter.locator("#add").evaluate("e => e.onclick !== null"),
                        "The interactive example did not finish loading.")
        # Edge can discard the first click while the dialog is moving the iframe.
        expect(q("#preview")).to_have_css("transform", "none")
        counter.locator("#add").click()
        expect(counter.locator("#count")).to_have_text("1")
        counter.locator("#add").click()
        expect(counter.locator("#count")).to_have_text("2")
        q("#preview [aria-label='推理 8 星']").click()
        q("#preview [aria-label='画面 9 星']").click()
        expect(q("#preview .total strong")).to_have_text("17")
        expect(card.locator(".total strong")).to_have_text("17")
        expect(q("header .state")).to_have_text("已保存")
        counter.locator("#add").click()
        page.keyboard.press("Escape")
        expect(q("#preview")).to_be_hidden()
        card.locator("[aria-label='画面 9 星']").click()
        expect(card.locator(".total strong")).to_have_text("8")
        expect(q("#finished")).to_have_text("0")
        expect(card.locator(".rank")).to_have_text("#1")
        q(".floating [data-do=tools]").click()
        q("#toolsPanel [data-do=refresh]").click()
        expect(q("#toolsPanel .state")).to_have_text("已同步")
        expect(card.locator(".reasoning output")).to_have_text("8")
        q("#B").fill("34")
        q("#truth button").click()
        expect(q("#toolsPanel .state")).to_have_text("已保存")
        page.keyboard.press("Escape")
        q(".toolbar select").select_option("visual")
        q(".toolbar input").fill("abc_")
        expect(q("article")).to_have_count(1)
        with page.expect_download() as download:
            q("header [data-do=export]").click()
        self.assertEqual(download.value.suggested_filename, "AI_Bench_榜单.csv")
        table = list(csv.reader(download.value.path().read_text(encoding="utf-8-sig").splitlines()))
        self.assertEqual(len(table), 3)
        self.assertEqual(table[1][6:], ["35", "正确", "34", "正确", "15 / 12 / 8", "8", "", "8", "正常"])
        q(".toolbar input").fill("NoMatch")
        q("#message [data-do=clear]").click()
        q("[data-view=list]").click()
        q("#theme").click()
        page.set_viewport_size({"width": 375, "height": 780})
        for view in ("list", "grid"):
            q("[data-view=" + view + "]").click()
            self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        card.locator(".cover").click()
        expect(q("aside")).to_be_visible()
        page.keyboard.press("Escape")
        original = self.root / "entries" / "ABC_练习.html"
        moved = original.rename(self.root / original.name)
        card.locator("[aria-label='画面 7 星']").click()
        expect(q(".floating [data-do=retry]")).to_be_visible()
        moved.rename(original)
        q(".floating [data-do=retry]").click()
        expect(q(".floating [data-do=retry]")).to_be_hidden()
        expect(q("header .state")).to_have_text("已保存", timeout=8000)
        result = json.loads((self.root / "scores.json").read_text(encoding="utf-8"))
        self.assertEqual(result["reviews"][original.name]["reasoning"], 8)
        self.assertEqual(result["reviews"][original.name]["visual"], 7)
        self.assertEqual(result["reviews"][original.name]["total"], 15)
        q(".floating [data-do=tools]").click()
        q("#toolsPanel [data-do=stop]").click()
        q("[data-do=confirmStop]").click()
        expect(q("#message h2")).to_have_text("评测服务已停止")
        self.service.join(2)
        self.assertFalse(self.service.is_alive())
        self.assertEqual(self.errors, [])

    def test_work_delete_from_card_and_preview(self):
        first = self.app.live.entries / "作品 #1.html"
        second = self.app.live.entries / "作品 #2.html"
        for file in (first, second):
            file.write_text(f"<h1>{file.stem}</h1>", encoding="utf-8")
        page = self.page
        q = page.locator
        page.goto(self.app.origin)
        expect(q(".headline h1")).to_have_text("作品榜单")
        expect(q("#board article [data-do=deleteWork]")).to_have_count(2)
        first_card = q("#board article").filter(has=q(f'.cover[title="{first.name}"]'))
        remaining = q("#board article").filter(has=q(f'.cover[title="{second.name}"]'))
        first_card.locator('[aria-label="推理 7 星"]').click()
        first_card.locator('[aria-label="画面 9 星"]').click()
        expect(q("header .state")).to_have_text("已保存", timeout=8000)
        expect(q("#finished")).to_have_text("1")
        expect(remaining.locator(".rank")).to_have_text("#2")
        scores = self.app.live.scores.read_bytes()
        self.assertEqual(json.loads(scores)["reviews"][first.name]["total"], 16)

        page.set_viewport_size({"width": 375, "height": 780})
        q('[data-view="list"]').click()
        first_card.locator('[data-do="deleteWork"]').click()
        expect(q("#pop")).to_be_visible()
        expect(q("#pop")).to_contain_text(first.name)
        expect(q("#pop [data-do=confirmDeleteWork]")).to_be_visible()
        q("#pop [data-do=cancelDeleteWork]").click()
        expect(q("#pop")).to_be_hidden()
        expect(q("#board article")).to_have_count(2)
        self.assertTrue(first.is_file())
        self.assertEqual(self.app.live.scores.read_bytes(), scores)

        first_card.locator('[data-do="deleteWork"]').click()
        q("#pop [data-do=confirmDeleteWork]").click()
        expect(q("#pop")).to_be_hidden()
        expect(q("#board article")).to_have_count(1)
        expect(q("#finished")).to_have_text("0")
        expect(q("#count")).to_have_text("1")
        expect(remaining.locator(".rank")).to_have_text("#1")
        self.assertFalse(first.exists())
        self.assertNotIn(first.name, json.loads(self.app.live.scores.read_bytes())["reviews"])
        self.assertTrue(second.is_file())

        remaining.locator(".cover").click()
        expect(q("#preview")).to_be_visible()
        q('#preview [data-do="deleteWork"]').click()
        expect(q("#pop")).to_be_visible()
        expect(q("#pop")).to_contain_text(second.name)
        q("#pop [data-do=confirmDeleteWork]").click()
        expect(q("#preview")).to_be_hidden()
        expect(q("#board article")).to_have_count(0)
        expect(q("#message h2")).to_have_text("还没有收录作品")
        self.assertFalse(second.exists())
        self.assertEqual(self.errors, [])


if __name__ == "__main__":
    unittest.main()
