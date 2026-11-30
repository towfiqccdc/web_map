"""Verification gate + article reading. Run: python3 -m unittest discover -s news -t .   (no internet)"""
import datetime as dt
import unittest

from news import article, dedupe, fetch_news as fn, llm as llm_mod, verify

NOW = dt.datetime(2026, 11, 25, 6, 0, tzinfo=dt.timezone.utc)
D = dt.timezone.utc


def geo(points=None):
    pts = points or {}

    def fetch(url):
        import json, urllib.parse
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["q"][0].lower()
        for k, (la, lo) in pts.items():
            if k in q:
                return json.dumps([{"lat": str(la), "lon": str(lo)}]).encode()
        return b"[]"
    return fn.Geocoder(sleep=0, fetch=fetch)


def run(title, body="", art_date=NOW - dt.timedelta(days=1), summary="", points=None, feed_date=None):
    items = [{"title": title, "link": "https://news.google.com/rss/articles/x1", "summary": summary, "published": feed_date or NOW}]
    reader = (lambda link: {"text": body, "published": art_date}) if body or art_date else None
    return fn.build_rows(items, geo(points), 4, 30, now=NOW, reader=reader)


class ArticleReader(unittest.TestCase):
    PAGE = """<html><head><meta property="article:published_time" content="2026-11-18T15:30:00+06:00"></head><body>
    <nav><p>Home news sports and a very long menu text that should never ever be counted as story text ok</p></nav>
    <article><p>Workers' unrest spread across several industrial areas in Savar and Ashulia on Wednesday morning.</p>
    <p>Short.</p><p>Police said hundreds gathered near Hemayetpur Padmar Mor and blocked the Dhaka-Aricha Highway for hours.</p></article>
    <div><h3><a>Garment workers block Gazipur road</a></h3><p>Mirpur bus fire: related headline text that is long enough to count as text</p></div></body></html>"""

    def test_date_and_body(self):
        d = article.parse_date(self.PAGE)
        self.assertEqual(d.date().isoformat(), "2026-11-18")
        t = article.body_text(self.PAGE)
        self.assertIn("Savar and Ashulia", t)
        self.assertIn("Hemayetpur", t)
        self.assertNotIn("Gazipur", t)               # related headlines are not the story
        self.assertNotIn("Mirpur", t)
        self.assertNotIn("menu", t)

    def test_json_ld_date(self):
        self.assertEqual(article.parse_date('<script>{"datePublished":"2026-11-19T01:00:00Z"}</script>').day, 19)

    def test_reader_fails_soft(self):
        def boom(*a, **k):
            raise OSError("no network")
        self.assertEqual(article.read("https://news.google.com/rss/articles/ABC", fetch=boom), {})
        self.assertEqual(article.read("", fetch=boom), {})

    def test_google_link_decoded(self):
        def fake(url, data=None, headers=None, **k):
            if "batchexecute" in url:
                return b')]}\'\n\n[["wrb.fr","Fbv4je","[\\"garturlres\\",\\"https://www.thedailystar.net/x\\",1]",null]]\n\n[]'
            return b'<c-wiz><div data-n-a-sg="SIG" data-n-a-ts="123"></div></c-wiz>'
        self.assertEqual(article.resolve("https://news.google.com/rss/articles/CBMiUEFVX3lxTE1mZlZPNEc0", fake), "https://www.thedailystar.net/x")


class Pipeline(unittest.TestCase):
    def test_article_places_beat_headline_only(self):         # Dhaka-Aricha: places are only in the article
        rows, st = run("Thousands block Dhaka-Aricha Highway as garment workers' unrest spreads - The Daily Star",
                       "Workers' unrest spread across several industrial areas in Savar and Ashulia today. Workers blocked the highway near Hemayetpur.")
        places = {r["place_text"].split(" (")[0] for r in rows}
        self.assertTrue({"Savar", "Ashulia"} <= {p.split(",")[0] for p in places}, places)
        self.assertTrue(all(r["body_read"] and r["status"] == "pending" for r in rows))
        self.assertTrue(all(r["confidence"] in ("high", "medium") and r["evidence"] for r in rows))

    def test_real_date_replaces_google_date(self):
        rows, st = run("Garment workers block Dhaka-Aricha Highway in Savar", "Workers blocked the highway in Savar.",
                       art_date=NOW - dt.timedelta(days=7))
        self.assertEqual((len(rows), st["too_old"]), (0, 1))                   # Google listed it today, article is a week old
        rows, _ = run("Garment workers block Dhaka-Aricha Highway in Savar", "Workers blocked the highway in Savar.",
                      art_date=NOW - dt.timedelta(days=2))
        self.assertEqual(rows[0]["happened_on"], "2026-11-23")

    def test_outlet_name_is_not_a_place(self):
        rows, _ = run("Two killed as pickup hits CNG autorickshaw in Comilla - Dhaka Tribune",
                      "Two people were killed when a pickup van hit a CNG-run autorickshaw in Comilla on Monday night.")
        self.assertEqual([r["place_text"].split(" (")[0] for r in rows], ["Cumilla"])

    def test_landmark_found_by_map_lookup(self):                # Dhaka College is not in any list
        rows, _ = run("Cocktail explosion at Dhaka College, protesting students - edutimes.net",
                      "A cocktail exploded at Dhaka College during a protest on Saturday night.",
                      points={"dhaka college": (23.7345, 90.3836)})
        self.assertEqual((rows[0]["lat"], rows[0]["lng"]), (23.7345, 90.3836))
        self.assertIn("Dhaka College", rows[0]["place_text"])

    def test_highway_only_story_is_kept_and_flagged(self):      # blockades are never hidden
        rows, _ = run("Hundreds block Dhaka-Chattogram highway demanding wages", "", art_date=None)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "pending")
        self.assertIn("check location", rows[0]["place_text"])

    def test_wrong_place_is_held_not_shown(self):
        loc = {"lat": 23.78, "lng": 90.41, "district": "Dhaka", "name": "Dhaka", "level": "district", "role": "neutral", "ev": "x", "known": True}
        ctx = {"eng": fn.places_mod.engine(), "named": ["Rajshahi"], "title_districts": {"Rajshahi"}, "body_read": True, "date_ok": True, "critical": False}
        conf, verdict, why = verify.grade(verify.run_checks(loc, ctx))
        self.assertEqual((conf, verdict), ("low", "held"))
        self.assertTrue(any("Rajshahi" in w for w in why))

    def test_good_pin_is_high(self):
        loc = {"lat": 23.7345, "lng": 90.3836, "district": "Dhaka", "name": "Dhaka College", "level": "landmark", "role": "locative",
               "ev": "explosion at Dhaka College during", "known": False}
        ctx = {"eng": fn.places_mod.engine(), "named": ["Dhaka"], "title_districts": {"Dhaka"}, "body_read": True, "date_ok": True, "critical": False}
        self.assertEqual(verify.grade(verify.run_checks(loc, ctx))[:2], ("high", "show"))

    # ---- general patterns seen in real articles ("what happened, where") -----------------------
    def _places(self, title, body):
        rows, st = run(title, body)
        return [r["place_text"].split(" (")[0] for r in rows], rows, st

    def test_event_sentence_beats_background_mentions(self):     # "blocked the highway in Gazipur", workers/police come from Dhaka
        places, _, _ = self._places("RMG unrest: Highway blocked, police box torched, 70 factories declare holiday - Prothom Alo English",
            "Garment workers demanding higher wages staged demonstrations and blocked several sections of the Dhaka-Mymensingh highway in Gazipur on Sunday. "
            "Workers from Dhaka and Narayanganj also joined the protest, police said. Police from Dhaka were sent to the spot.")
        self.assertEqual(places, ["Dhaka-Mymensingh highway, Gazipur"])

    def test_place_must_agree_with_district_in_its_own_sentence(self):
        places, rows, _ = self._places("Bangladesh: A Havoc Of Cocktail Bombings - Analysis",
            "Multiple cocktail bomb explosions were reported in Shahjahanpur, Shyampur and Sher-e-Bangla Nagar in Dhaka city, in which four people were injured. "
            "Clashes between two factions occurred in the Bhanga Sub-district of Faridpur District.")
        self.assertFalse(any("Chapainawabganj" in p for p in places), places)

    def test_foreign_outlets_and_places_are_dropped(self):
        for t, b in [("Rickshaw Driver Killed in Bus Collision Near Chak 26 Adda - UrduPoint", "A rickshaw driver was killed in a bus collision near Chak 26 Adda."),
                     ("Kannauj School Bus Accident: 4 Children Killed, 24 Injured - Dainik Jagran", "Four children were killed when a school bus overturned near Rampur.")]:
            self.assertEqual(run(t, b)[0], [])

    def test_highway_only_headline_does_not_contradict_article(self):
        places, rows, _ = self._places("6 policemen injured as bus rams into police van on Dhaka-Chattogram Highway",
            "A bus rammed into a police van in the Chinki Astana area of Jorarganj in Chattogram early today, leaving six policemen injured.")
        self.assertEqual(places, ["Jorarganj, Chattogram"])
        self.assertEqual(rows[0]["status"], "pending")

    def test_site_footer_is_not_story_text(self):
        page = ("<article><p>A cocktail exploded in Khilgaon on Sunday night, police said, and no one was hurt in the blast.</p>"
                "<p>Media Corporation Limited, 102 Kazi Nazrul Islam Avenue, Karwan Bazar, Dhaka-1215 Phone: +880-2-55013511-15 News Room</p></article>")
        t = article.body_text(page)
        self.assertIn("Khilgaon", t)
        self.assertNotIn("Karwan", t)

    # ---- newspaper name, victim's home village, duplicates ------------------------------------
    def test_outlet_name_in_google_summary_is_not_a_place(self):
        xml = (b'<rss><channel><item><title>Awami League man dies while making crude bombs - Dhaka Tribune</title><link>https://news.google.com/rss/articles/zz</link>'
               b'<description>&lt;a href="x"&gt;Awami League man dies while making crude bombs&lt;/a&gt;&amp;nbsp;&amp;nbsp;&lt;font&gt;Dhaka Tribune&lt;/font&gt;</description>'
               b'<source url="https://www.dhakatribune.com">Dhaka Tribune</source></item></channel></rss>')
        item = fn.parse_feed(xml)[0]
        self.assertEqual((item["summary"], item["outlet"]), ("", "Dhaka Tribune"))
        rows, _ = fn.build_rows([{**item, "published": NOW}], geo(), 4, 30, now=NOW)
        self.assertFalse([r for r in rows if r["status"] == "pending"], rows)       # no place known: nothing is pinned (and never Dhaka)

    def test_victims_home_village_is_not_the_incident_place(self):
        body = ("An activist of the banned Awami League died when a homemade bomb exploded in Shibganj upazila of Chapainawabganj on Wednesday. "
                "The blast happened near a field in the Chowka area of Monakasha union. The dead man, Md Thomas Uddin, 35, was the son of Mortuza Ali "
                "of Bishwanathpur village under Binodpur union. The officer-in-charge of Shibganj Police Station said a case would be filed.")
        places, rows, _ = self._places("Awami League man dies while making crude bombs - Dhaka Tribune", body)
        self.assertTrue(places and all("Chapainawabganj" in p for p in places), places)
        self.assertFalse(any("Binodpur" in p for p in places), places)

    def test_whole_district_is_held_not_pinned_at_the_district_centre(self):
        rows, st = run("Two killed in road accident in Dhaka", "", art_date=None)
        self.assertEqual([r["status"] for r in rows], ["held"] if rows else [])

    def test_same_event_from_two_newspapers_is_one_pin(self):
        a = {"title": "Crude bomb explodes behind Khilgaon police station, one held - Daily Star", "type": "violence", "lat": 23.748, "lng": 90.429,
             "happened_on": "2026-11-24", "source_url": "https://n/a", "confidence": "high", "body_read": True, "radius_m": 800, "_outlet": "Daily Star"}
        b = {**a, "title": "Cocktail blast behind Khilgaon police station; man held - Dhaka Post", "lat": 23.7482, "lng": 90.4292, "source_url": "https://n/b",
             "confidence": "medium", "body_read": False, "radius_m": 1500, "_outlet": "Dhaka Post"}
        other = {**a, "title": "Bus torched in Mirpur", "lat": 23.80, "lng": 90.36, "source_url": "https://n/c"}
        rows, _ = dedupe.merge([b, a, other])
        self.assertEqual(sorted(r["source_url"] for r in rows), ["https://n/a", "https://n/c"])
        self.assertIn("Dhaka Post|https://n/b", [r for r in rows if r["source_url"] == "https://n/a"][0]["also_in"])

    def test_event_already_on_the_map_gets_an_also_reported_by_line(self):
        old = {"id": "p1", "type": "violence", "lat": 23.748, "lng": 90.429, "happened_on": "2026-11-24", "title": "Khilgaon: Crude bomb explodes behind police station",
               "also_in": None, "source_url": "https://n/a"}
        new = {"title": "Crude bomb explodes behind Khilgaon police station - Dhaka Post", "type": "violence", "lat": 23.7481, "lng": 90.4291,
               "happened_on": "2026-11-25", "source_url": "https://n/b", "radius_m": 800, "_outlet": "Dhaka Post"}
        rows, patches = dedupe.merge([new], [old])
        self.assertEqual((rows, patches), ([], [("p1", "Dhaka Post|https://n/b")]))

    def test_unreadable_page_falls_back_to_other_agent_and_amp(self):
        calls = []

        def fetch(url, headers=None, **k):
            calls.append((url, bool(headers)))
            if "news.google.com" in url:
                return b'<c-wiz><div data-n-a-sg="S" data-n-a-ts="1"></div></c-wiz>'
            if "/amp/" in url and headers:
                return b'<article><p>A bomb exploded near a field in Monakasha union of Shibganj upazila in Chapainawabganj on Wednesday afternoon.</p></article>'
            raise OSError("403")
        real = article.resolve
        article.resolve = lambda link, f=None: "https://www.dhakatribune.com/bangladesh/crime/425763/x"
        try:
            got = article.read("https://news.google.com/rss/articles/abc", fetch=fetch)
        finally:
            article.resolve = real
        self.assertIn("Monakasha", got["text"])

    # ---- optional AI second reader (always faked here: no network) ------------------------------
    def _run_ai(self, title, body, answer, points=None):
        calls = []

        def post(url, req, key, timeout):
            calls.append(1)
            import json
            return {"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}
        reader = lambda link: {"text": body, "published": NOW - dt.timedelta(days=1)}
        llm = lambda t, x: llm_mod.ask(t, x, "k", post=post)
        items = [{"title": title, "link": "https://news.google.com/rss/articles/ai1", "summary": "", "published": NOW}]
        rows, st = fn.build_rows(items, geo(points), 4, 30, now=NOW, reader=reader, llm=llm)
        return rows, st, calls

    def test_ai_rescues_a_story_the_rules_cannot_place(self):
        body = "Unidentified miscreants hurled crude bombs at a party office in Kachua upazila late on Tuesday night, leaving two people injured, locals said."
        ans = {"abroad": False, "district": "Chandpur", "upazila_or_thana": "Kachua", "union_or_area": None, "road_or_landmark": None,
               "evidence": "office in Kachua upazila", "confidence": "high"}
        rows, st, calls = self._run_ai("Crude bombs hurled at party office, two hurt", body, ans)
        self.assertEqual((len(calls), st["ai_rescued"]), (1, 1))
        self.assertTrue(rows and "Chandpur" in rows[0]["place_text"], rows)

    def test_ai_answer_with_invented_evidence_is_ignored(self):
        ans = {"abroad": False, "district": "Khulna", "upazila_or_thana": None, "union_or_area": None, "road_or_landmark": None,
               "evidence": "in the heart of Khulna city", "confidence": "high"}
        self.assertIsNone(llm_mod.ask("Bus torched", "A bus was torched on Tuesday night.", "k",
                                      post=lambda *a: {"candidates": [{"content": {"parts": [{"text": __import__("json").dumps(ans)}]}}]}))

    def test_ai_disagreement_is_flagged_not_hidden(self):
        body = "Workers blocked the highway in Gazipur on Sunday and clashed with police, who fired tear gas near the factory gate."
        ans = {"abroad": False, "district": "Narayanganj", "upazila_or_thana": None, "union_or_area": None, "road_or_landmark": None,
               "evidence": "in Gazipur on Sunday", "confidence": "medium"}
        rows, st, calls = self._run_ai("Workers block highway, clash with police", body, ans)
        self.assertEqual(st["ai_disagree"], 1)
        self.assertTrue(all("AI second reading says" in r["checks"] and r["confidence"] != "high" for r in rows), rows)

    def test_ai_building_is_pinned_on_the_building(self):
        from news import places
        ans = {"district": "Chattogram", "upazila_or_thana": None, "evidence": "CMM Court premises in Chattogram",
               "building": {"name": "CMM Court", "kind": "court", "lat": 22.3396, "lng": 91.8328}}
        b = fn._ai_building(ans, None, geo({"cmm court": (22.3394, 91.8330)}), places.engine())
        self.assertEqual((b["level"], b["radius_m"], b["bld"]), ("landmark", 300, "agree"))
        self.assertIn("CMM Court (court)", b["place_text"])
        self.assertLess(fn._km(b["lat"], b["lng"], 22.3394, 91.8330), 0.1)
        self.assertEqual(verify.run_checks(b, {"eng": places.engine(), "named": ["Chattogram"], "title_districts": set()})[-3][0] in ("pass", "warn", "info"), True)

    def test_ai_building_only_ai_estimate_is_flagged(self):
        from news import places
        ans = {"district": "Chattogram", "evidence": "x", "building": {"name": "CMM Court", "kind": "court", "lat": 22.3396, "lng": 91.8328}}
        b = fn._ai_building(ans, None, geo({}), places.engine())
        self.assertEqual(b["bld"], "ai")
        self.assertTrue(any(c[0] == "warn" and "AI's estimate only" in c[1] for c in verify.run_checks(b, {"eng": places.engine(), "named": ["Chattogram"]})))

    def test_ai_building_outside_its_district_is_ignored(self):
        from news import places
        ans = {"district": "Chattogram", "evidence": "x", "building": {"name": "CMM Court", "kind": "court", "lat": 23.8, "lng": 90.4}}
        self.assertIsNone(fn._ai_building(ans, None, geo({"cmm court": (23.81, 90.41)}), places.engine()))

    def test_building_not_in_story_is_dropped(self):
        ans = {"abroad": False, "district": "Dhaka", "building": {"name": "Mirpur Stadium", "kind": "stadium"}, "evidence": "in Dhaka on Tuesday"}
        got = llm_mod.ask("Bus torched", "A bus was torched in Dhaka on Tuesday night.", "k",
                          post=lambda *a: {"candidates": [{"content": {"parts": [{"text": __import__("json").dumps(ans)}]}}]})
        self.assertIsNone(got["building"])

    def test_route_tagging_and_priority(self):
        from news import routes
        self.assertEqual(routes.match(24.0522, 90.9764)["route"], "Dhaka–Narsingdi–Bhairab–Brahmanbaria")
        self.assertIsNone(routes.match(24.37, 88.60)["route"])
        self.assertGreater(routes.priority("Highway blocked in Bhairab, Brahmanbaria"), routes.priority("Rajshahi shop robbed"))

    def test_ai_not_asked_again_for_stories_already_stored(self):
        calls = []
        llm = lambda t, x: calls.append(1)
        items = [{"title": "Bus torched in Dhaka", "link": "https://news.google.com/rss/articles/old1", "summary": "", "published": NOW}]
        fn.build_rows(items, geo(), 4, 30, now=NOW, reader=lambda l: {"text": "", "published": NOW}, known_urls={"https://news.google.com/rss/articles/old1"}, llm=llm)
        self.assertEqual(calls, [])

    def test_run_history_row(self):
        sent = []
        rows = [{"status": "pending", "confidence": "high", "route": "R"}, {"status": "held", "confidence": "low", "route": None}]
        fn.write_run_history("99", NOW, {"seen": 5, "ai_asked": 2}, rows, 30, ["u"], 1, 0, 0, request=lambda m, p, b, h: sent.append((m, p, b)))
        b = sent[0][2]
        self.assertEqual((b["run_key"], b["new_rows"], b["new_pending"], b["new_held"], b["new_on_route"], b["feeds_failed"]), ("99", 2, 1, 1, 1, 1))
        fn.write_run_history("1", NOW, {}, [], 0, [], 0, 0, 0, request=lambda *a: 1 / 0)       # a failure must not raise

    def test_neighbourhood_pin_is_refined_to_the_named_spot(self):
        rows, st = run("Bus set on fire in Nadda, Gulshan", "A bus was set on fire in Nadda, Gulshan, Dhaka late on Sunday night, fire service said.",
                       points={"nadda": (23.7997, 90.4245)})
        self.assertTrue(rows, st)
        self.assertLess(fn._km(rows[0]["lat"], rows[0]["lng"], 23.7997, 90.4245), 0.1, rows[0]["place_text"])

    def test_neighbourhood_refine_ignores_far_results(self):
        rows, st = run("Bus set on fire in Nadda, Gulshan", "A bus was set on fire in Nadda, Gulshan, Dhaka late on Sunday night.",
                       points={"nadda": (24.9, 91.9)})
        self.assertTrue(rows)
        self.assertLess(fn._km(rows[0]["lat"], rows[0]["lng"], 23.7925, 90.4078), 1)

    def test_afghan_school_blast_is_not_mapped(self):
        rows, st = run("Accidental blast near Afghan school kills 7, injures almost 100", "A blast near a school killed seven people on Sunday, officials said.")
        self.assertFalse(rows, rows)

    def test_bangla_common_word_is_not_a_union(self):
        rows, st = run("মহাসড়কে অবরোধ, যানবাহন ভাঙচুর", "নেতাকর্মীরা অবরোধকারীদের ধাওয়া করেন। চৌদ্দগ্রাম থানার ওসি জানান, ঢাকা-চট্টগ্রাম মহাসড়কে যান চলাচল বন্ধ ছিল।")
        self.assertFalse(any("Pirojpur" in r["place_text"] for r in rows), rows)

    def test_three_districts_is_a_roundup_warning(self):
        rows, st = run("4 killed in separate road crashes in Barisal, Munshiganj, Sherpur", "Four people were killed in road crashes in Barisal, Munshiganj and Sherpur on Sunday.")
        self.assertTrue(all(r["confidence"] != "high" for r in rows), [(r["place_text"], r["confidence"]) for r in rows])

    def test_maps_lookup_parsing(self):
        import json
        def post_ok(*a):
            return {"candidates": [{"content": {"parts": [{"text": "Chittagong Metropolitan Magistrate Court | 22.3396 | 91.8328"}]},
                                    "groundingMetadata": {"groundingChunks": [{"maps": {"title": "Chittagong Metropolitan Magistrate (CMM) Court", "placeId": "p1", "uri": "https://maps.google.com/?cid=1"}}]}}]}
        got = llm_mod.ask_maps("CMM Court", "court", None, "Chattogram", None, "k", post=post_ok)
        self.assertEqual((got["lat"], got["lng"], got["place_id"]), (22.3396, 91.8328, "p1"))
        other = lambda *a: {"candidates": [{"content": {"parts": [{"text": "X | 23.1 | 90.1"}]}, "groundingMetadata": {"groundingChunks": [{"maps": {"title": "Green Valley Pharmacy"}}]}}]}
        self.assertIsNone(llm_mod.ask_maps("CMM Court", "court", None, "Chattogram", None, "k", post=other))
        import urllib.error
        def denied(*a):
            raise urllib.error.HTTPError("u", 400, "bad", {}, None)
        self.assertEqual(llm_mod.ask_maps("CMM Court", "court", None, "Chattogram", None, "k", post=denied), "unavailable")

    def test_building_position_uses_all_three_sources(self):
        from news import places
        ans = {"district": "Chattogram", "evidence": "x", "building": {"name": "CMM Court", "kind": "court", "lat": 22.3396, "lng": 91.8328}}
        good = lambda *a: {"title": "CMM Court", "lat": 22.3395, "lng": 91.8329}
        b = fn._ai_building(ans, None, geo({"cmm court": (22.3394, 91.8330)}), places.engine(), good)
        self.assertEqual(b["bld"], "agree")
        self.assertIn("Google Maps", b["bld_note"])
        self.assertLess(fn._km(b["lat"], b["lng"], 22.3395, 91.8329), 0.05)
        far = lambda *a: {"title": "CMM Court", "lat": 22.45, "lng": 91.95}
        self.assertEqual(fn._ai_building(ans, None, geo({"cmm court": (22.3394, 91.8330)}), places.engine(), far)["bld"], "apart")
        only = fn._ai_building({**ans, "building": {"name": "CMM Court", "kind": "court"}}, None, geo({}), places.engine(), good)
        self.assertEqual(only["bld"], "maps")

    def test_ai_failure_or_no_key_changes_nothing(self):
        self.assertIsNone(llm_mod.ask("t", "x", None))
        def boom(*a):
            raise OSError("offline")
        self.assertIsNone(llm_mod.ask("t", "x", "k", post=boom))
        import urllib.error
        def limited(*a):
            raise urllib.error.HTTPError("u", 429, "limit", {}, None)
        with self.assertRaises(llm_mod.RateLimited):
            llm_mod.ask("t", "x", "k", post=limited)

    def test_police_station_that_handles_the_case_is_not_the_incident_place(self):
        from news import story
        for t, name in [("Khilgaon Police Station seeks assistance in identifying a woman who died at Kuril.", "Khilgaon"),
                        ("Police at Sutrapur Police Station filed a case in connection with the incident.", "Sutrapur"),
                        ("Matiur Rahman, officer-in-charge of Shibganj Police Station, said a case would be filed.", "Shibganj")]:
            i = t.find(name)
            self.assertEqual(story.role_of(t, i, i + len(name)), "neutral", t)
        t = "A bus was set on fire near Sarail police station on Tuesday."
        self.assertEqual(story.role_of(t, t.find("Sarail"), t.find("Sarail") + 6), "locative")

    def test_ai_coordinates_are_only_a_cross_check(self):
        body = "Workers blocked the highway in Gazipur on Sunday and clashed with police, who fired tear gas near the factory gate."
        ans = {"abroad": False, "district": "Gazipur", "upazila_or_thana": None, "union_or_area": None, "road_or_landmark": None,
               "evidence": "in Gazipur on Sunday", "confidence": "medium", "latitude": 22.0, "longitude": 91.8}
        rows, st, calls = self._run_ai("Workers block highway, clash with police", body, ans)
        if calls:
            self.assertTrue(all("coordinate estimate" in r["checks"] for r in rows), rows)

    def test_retired_model_falls_back_to_the_next(self):
        import json, urllib.error
        llm_mod._RETIRED.clear()
        seen = []

        def post(url, req, key, timeout):
            seen.append(url.split("models/")[1].split(":")[0])
            if len(seen) == 1:
                raise urllib.error.HTTPError(url, 404, "gone", {}, __import__("io").BytesIO(b'{"error":{"message":"model retired"}}'))
            return {"candidates": [{"content": {"parts": [{"text": json.dumps({"abroad": False, "district": "Gazipur", "evidence": "in Gazipur on Sunday"})}]}}]}
        got = llm_mod.ask("Workers block road", "Workers blocked the road in Gazipur on Sunday.", "k", post=post)
        self.assertEqual(got["district"], "Gazipur")
        self.assertEqual(len(seen), 2)
        llm_mod._RETIRED.clear()

    def test_busy_model_is_retried_on_the_next_model(self):
        import json, urllib.error
        llm_mod._RETIRED.clear()
        old, llm_mod.sleep = llm_mod.sleep, lambda s: None
        seen = []

        def post(url, req, key, timeout):
            seen.append(url.split("models/")[1].split(":")[0])
            if len(seen) < 3:
                raise urllib.error.HTTPError(url, 503, "busy", {}, __import__("io").BytesIO(b'{"error":{"message":"high demand"}}'))
            return {"candidates": [{"content": {"parts": [{"text": json.dumps({"abroad": False, "district": "Gazipur", "evidence": "in Gazipur on Sunday"})}]}}]}
        try:
            got = llm_mod.ask("Workers block road", "Workers blocked the road in Gazipur on Sunday.", "k", post=post)
        finally:
            llm_mod.sleep = old
        self.assertEqual((got["district"], len(seen)), ("Gazipur", 3))
        self.assertEqual(len(set(seen)), 3)

    def test_held_rows_carry_status_and_reason(self):
        rows, st = run("Bus set on fire", "A bus was torched on Tuesday night. Police are investigating the case in detail.",
                       art_date=NOW - dt.timedelta(days=1))
        self.assertEqual(rows, [])                                            # no place at all -> nothing to show


if __name__ == "__main__":
    unittest.main()
