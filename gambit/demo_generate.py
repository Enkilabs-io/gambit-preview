#!/usr/bin/env python3
"""
Generate a plausible DEMO dataset and render it through the real audit
output writers - so you can preview the Excel + HTML deliverables without
running a live crawl.

This is SIMULATED data. Run it with `make demo` (or `python3 gambit/digest.py demo`).
For real results, run `make run` against your own watchlist.
"""
import datetime as dt
import os
import random

import clock
from pathlib import Path

from audit import (
    DomainAudit, AI_BOTS, score_audit, enrich_audit,
    write_xlsx, write_html,
)

random.seed(42)

# A fictional cohort of companies from mixed industries: mostly traditional
# sites (expected: no llms.txt, partial modern meta) plus a few more modern ones.
FIRMS = [
    # domain, company, profile (all fictional; .example is a reserved TLD)
    ("harborvale.example", "Harbor Vale Software", "traditional"),
    ("alderbooth.example", "Alder Booth Logistics", "traditional"),
    ("beaconhart.example", "Beacon Hart Health", "traditional"),
    ("cedarreed.example", "Cedar Reed Foods", "traditional"),
    ("summitgrant.example", "Summit Grant Energy", "traditional"),
    ("graniteshaw.example", "Granite Shaw Capital", "traditional"),
    ("junipercross.example", "Juniper Cross Outfitters", "traditional"),
    ("larchpierce.example", "Larch Pierce Studios", "restrictive"),
    ("meridianmoss.example", "Meridian Moss Labs", "traditional"),
    ("northgatehale.example", "Northgate Hale Supply", "traditional"),
    ("oakridgelane.example", "Oakridge Lane Software", "modern"),
    ("pinecrestblake.example", "Pinecrest Blake Logistics", "traditional"),
    ("quarrymarsh.example", "Quarry Marsh Health", "traditional"),
    ("redwoodsterling.example", "Redwood Sterling Foods", "modern"),
    ("silverlineprice.example", "Silverline Price Energy", "restrictive"),
    ("tidewaterlowell.example", "Tidewater Lowell Capital", "restrictive"),
    ("umberrowe.example", "Umber Rowe Outfitters", "traditional"),
    ("vantagehayes.example", "Vantage Hayes Studios", "traditional"),
    ("willowfinch.example", "Willow Finch Labs", "sparse"),
    ("yardleywells.example", "Yardley Wells Supply", "traditional"),
    ("ashfordvale.example", "Ashford Vale Software", "sparse"),
    ("bramblebooth.example", "Bramble Booth Logistics", "traditional"),
    ("copperhart.example", "Copper Hart Health", "traditional"),
    ("dunmorereed.example", "Dunmore Reed Foods", "traditional"),
    ("eastwickgrant.example", "Eastwick Grant Energy", "traditional"),
    ("fairhavenshaw.example", "Fairhaven Shaw Capital", "traditional"),
    ("glenwoodcross.example", "Glenwood Cross Outfitters", "traditional"),
    ("hawthornepierce.example", "Hawthorne Pierce Studios", "tech-forward"),
    ("ironbridgemoss.example", "Ironbridge Moss Labs", "tech-forward"),
    ("kestrelhale.example", "Kestrel Hale Supply", "tech-forward"),
    ("lakeshorelane.example", "Lakeshore Lane Software", "traditional"),
    ("millbrookblake.example", "Millbrook Blake Logistics", "traditional"),
    ("newcastlemarsh.example", "Newcastle Marsh Health", "modern"),
    ("orchardsterling.example", "Orchard Sterling Foods", "traditional"),
    ("prescottprice.example", "Prescott Price Energy", "traditional"),
    ("ravennalowell.example", "Ravenna Lowell Capital", "traditional"),
    ("stonebridgerowe.example", "Stonebridge Rowe Outfitters", "traditional"),
    ("thornburyhayes.example", "Thornbury Hayes Studios", "traditional"),
    ("uplandfinch.example", "Upland Finch Labs", "tech-forward"),
    ("westmerewells.example", "Westmere Wells Supply", "traditional"),
    ("brightwatervale.example", "Brightwater Vale Software", "traditional"),
    ("coldspringbooth.example", "Coldspring Booth Logistics", "tech-forward"),
    ("driftwoodhart.example", "Driftwood Hart Health", "traditional"),
    ("elmsteadreed.example", "Elmstead Reed Foods", "traditional"),
    ("foxglovegrant.example", "Foxglove Grant Energy", "traditional"),
    ("greystoneshaw.example", "Greystone Shaw Capital", "traditional"),
    ("holliscross.example", "Hollis Cross Outfitters", "sparse"),
    ("ivywoodpierce.example", "Ivywood Pierce Studios", "traditional"),
    ("kingsleymoss.example", "Kingsley Moss Labs", "tech-forward"),
    ("lindenhale.example", "Linden Hale Supply", "modern"),
]


def synthesize(domain: str, company: str, profile: str) -> DomainAudit:
    a = DomainAudit(domain=domain, company_name=company)
    a.uses_https = True
    a.homepage_status = 200

    # Illustrative, made-up rates for the fictional demo cohort (not measured data):
    #   - llms.txt adoption: ~1%
    #   - robots.txt: ~92%
    #   - AI bot blocking: 25-50% depending on stance
    #   - sitemap: ~88%
    #   - schema.org: ~35% (Organization, LocalBusiness)
    #   - og tags: ~90%
    #   - meta desc: ~95%
    if profile == "modern":
        llms = random.random() < 0.05
        has_robots = True
        blocks = random.choice([[], ["GPTBot", "CCBot"], ["GPTBot"]])
        has_sitemap = True
        has_schema = random.random() < 0.6
        schema_types = random.choice([["Organization", "LocalBusiness"], ["Organization"], ["LocalBusiness"]])
        has_og = True
        has_desc = True
    elif profile == "tech-forward":
        llms = random.random() < 0.08
        has_robots = True
        blocks = random.choice([[], [], ["GPTBot", "CCBot", "ClaudeBot"]])
        has_sitemap = True
        has_schema = random.random() < 0.75
        schema_types = random.choice([["Organization", "LocalBusiness", "WebSite"], ["Organization"], ["LocalBusiness", "WebSite"]])
        has_og = True
        has_desc = True
    elif profile == "restrictive":
        llms = False
        has_robots = True
        blocks = list(AI_BOTS)
        has_sitemap = True
        has_schema = False
        schema_types = []
        has_og = True
        has_desc = True
    elif profile == "sparse":
        llms = False
        has_robots = random.random() < 0.6
        blocks = []
        has_sitemap = random.random() < 0.5
        has_schema = False
        schema_types = []
        has_og = random.random() < 0.5
        has_desc = random.random() < 0.7
    else:  # traditional
        llms = False
        has_robots = random.random() < 0.95
        blocks = random.choice([[], ["GPTBot"], ["GPTBot", "CCBot"], ["GPTBot", "CCBot", "ClaudeBot", "PerplexityBot"]])
        has_sitemap = random.random() < 0.88
        has_schema = random.random() < 0.35
        schema_types = random.choice([["Organization"], ["LocalBusiness"], ["Organization", "LocalBusiness"], []])
        has_og = random.random() < 0.9
        has_desc = random.random() < 0.95

    a.has_llms_txt = llms
    a.llms_txt_size = random.randint(800, 3200) if llms else 0
    a.llms_txt_valid = llms
    a.has_llms_full_txt = llms and random.random() < 0.4
    a.llms_full_txt_size = random.randint(8000, 30000) if a.has_llms_full_txt else 0

    a.has_robots_txt = has_robots
    a.blocked_ai_bots = blocks
    a.allowed_ai_bots = [b for b in AI_BOTS if b not in blocks]  # no robots.txt = all allowed, as in the scanner
    if not has_robots:
        a.robots_ai_policy = "no_robots"
    elif not blocks:
        a.robots_ai_policy = "unrestricted"
    elif len(blocks) >= len(AI_BOTS):
        a.robots_ai_policy = "blocks_all_ai"
    else:
        a.robots_ai_policy = "selective"

    a.has_sitemap = has_sitemap
    a.sitemap_url_count = random.randint(200, 8000) if has_sitemap else 0
    a.has_schema_org = has_schema
    a.schema_types = schema_types if has_schema else []
    a.has_og_tags = has_og
    a.has_meta_description = has_desc

    a.ai_readiness_score, a.priority, a.findings, a.score_breakdown = score_audit(a)

    # Synthetic hiring signal (does not affect the score).
    # ~60% of companies expose a public ATS board in this synthetic cohort.
    if random.random() < 0.60:
        a.ats_provider = random.choice(["greenhouse", "lever", "ashby"])
        a.ats_token = domain.split(".")[0]
        depts = ["Engineering", "Sales", "Support", "Marketing", "IT", "Recruiting"]
        titles = ["Software Engineer", "Account Executive", "Support Specialist", "Marketing Manager",
                  "Data Analyst", "IT Specialist", "Recruiter", "Business Development Lead"]
        n = random.randint(2, 18)
        postings = []
        for _ in range(n):
            days = random.randint(0, 120)
            posted = (dt.date.fromisoformat(clock.today_iso()) - dt.timedelta(days=days)).isoformat()
            postings.append({
                "title": random.choice(titles),
                "department": random.choice(depts),
                "location": random.choice(["Remote - US", "New York, NY", "Chicago, IL", "London"]),
                "posted_at": posted,
            })
        a.job_postings = postings
        a.job_count = len(postings)
        a.hiring_velocity_30d = sum(1 for p in postings if p["posted_at"] >= (dt.date.fromisoformat(clock.today_iso()) - dt.timedelta(days=30)).isoformat())

    enrich_audit(a)
    return a


def main():
    os.umask(0o077)  # generated files are private to the user running Gambit
    results = [synthesize(d, c, p) for d, c, p in FIRMS]
    out = Path(os.environ.get("GAMBIT_DATA_DIR") or "data") / "output"
    out.mkdir(parents=True, exist_ok=True)
    xlsx = out / "ai_readiness_audit_DEMO.xlsx"
    html = out / "ai_readiness_audit_DEMO.html"
    write_xlsx(results, xlsx)
    write_html(results, html,
               cohort_label="Fictional demo cohort (mixed industries)",
               report_title="Fictional demo cohort - AI Readiness",
               brand_line="DEMO output · AI Readiness Audit Tool")

    total = len(results)
    n_llms = sum(1 for r in results if r.has_llms_txt)
    n_block = sum(1 for r in results if r.robots_ai_policy == "blocks_all_ai")
    n_critical = sum(1 for r in results if r.priority == "Critical Gap")
    avg = sum(r.ai_readiness_score for r in results) / total

    print(f"DEMO dataset rendered ({total} domains).")
    print(f"  Avg score        : {avg:.1f} / 100")
    print(f"  llms.txt         : {n_llms}/{total}")
    print(f"  Blocks all AI    : {n_block}/{total}")
    print(f"  Critical Gap     : {n_critical}/{total}")
    print(f"  Excel : {xlsx}")
    print(f"  HTML  : {html}")


if __name__ == "__main__":
    main()
