from __future__ import annotations

from portal_reader import parse_portals


def check(label: str, condition: bool) -> None:
    if not condition:
        raise AssertionError(label)
    print(f"PASS {label}")


def _portal(company: str) -> dict:
    matches = [p for p in parse_portals() if p.get("company") == company]
    if not matches:
        raise AssertionError(f"portal missing: {company}")
    return matches[0]


def test_direct_endpoint_routes() -> None:
    expected = {
        "Accenture": "accenture_elastic",
        "Apple": "apple_jobs",
        "Cognizant": "cognizant_xml",
        "Google": "google_careers",
        "STMicroelectronics": "eightfold",
        "American Express": "oracle",
        "Citibank": "talentbrew",
        "AstraZeneca": "talentbrew",
        "Eli Lilly": "phenom_ssr",
        "Cisco": "phenom_ssr",
        "BCG": "phenom_ssr",
        "LTIMindtree": "ripplehire",
        "GMR Group": "sap_jobs2web_html",
        "HP (HPE)": "phenom_ssr",
        "HiLabs": "hilabs_careers",
        "Tata Elxsi": "tata_elxsi",
        "Vector Consulting Group": "vector_consulting",
        "DE Shaw": "deshaw_india",
        "IntouchCX": "intouchcx",
        "Microsoft": "microsoft_careers",
        "MSCI": "msci_algolia",
        "Black Brix": "blackbrix_jobs",
        "ARM Holdings": "talentbrew",
        "Godrej Consumer Products": "phenom_ssr",
        "Philip Morris International": "phenom_ssr",
        "Publicis Sapient": "publicis_sapient",
        "Samvardhana Motherson": "motherson_careers",
        "ServiceNow": "cognizant_xml",
        "Societe Generale": "oracle",
        "Thoughtworks": "thoughtworks",
        "Visa": "workday",
        "InMobi": "greenhouse",
        "CRISIL": "zwayam",
        "NVIDIA": "pcsx",
        "Micron Technology": "pcsx",
        "Qualcomm": "pcsx",
        "PayPal": "pcsx",
        "Snowflake": "ashby",
        "Rippling": "rippling",
        "Nutanix": "dejobs_rss",
        "Palo Alto Networks": "talentbrew",
        "Anthropic": "greenhouse",
        "Postman": "workday",
        "Zuora": "greenhouse",
        "Cloudflare": "greenhouse",
        "Point72": "greenhouse",
        "Optiver": "greenhouse",
        "Figma": "greenhouse",
        "GitLab": "greenhouse",
        "Druva": "greenhouse",
        "Sumo Logic": "greenhouse",
        "Netskope": "greenhouse",
        "HackerRank": "greenhouse",
        "Observe.ai": "greenhouse",
        "ClickHouse": "ashby",
        "DAT Freight & Analytics": "greenhouse",
        "Energy Exemplar": "greenhouse",
        "AlphaSense India": "greenhouse",
        "Bluevine India": "greenhouse",
        "Kaseya": "greenhouse",
        "NICE": "greenhouse",
        "Ivalua": "greenhouse",
        "Abacus Insights": "greenhouse",
        "JAGGAER": "icims_html",
        "UiPath": "ashby",
        "Airwallex": "ashby",
        "Notion": "ashby",
        "Atlan": "ashby",
        "Cartesia": "ashby",
        "Fermi AI": "ashby",
        "Flagright": "ashby",
        "Skylo Technologies": "ashby",
        "Cognition": "ashby",
        "Sarvam AI": "ashby",
        "Skyflow": "ashby",
        "Lyric": "ashby",
        "NETGEAR": "ashby",
        "Pebl": "ashby",
        "SentiLink": "ashby",
        "Costco Wholesale": "talent500",
        "Workday": "workday",
        "Sprinklr": "workday",
        "Automation Anywhere": "workday",
        "Vanguard Group": "workday",
        "KLA Corporation": "workday",
        "Carrier Global": "workday",
        "ThoughtSpot": "workday",
        "Cohesity": "workday",
        "BrowserStack": "workday",
        "Western Digital": "smartrecruiters",
        "SAP": "smartrecruiters",
        "Genpact": "workday",
        "Boeing": "talentbrew",
        "Infineon Technologies": "pcsx",
        "Lam Research": "pcsx",
        "Teradyne": "sap_jobs2web_html",
        "McDonald's GCC": "sap_jobs2web_html",
        "Vertiv": "oracle",
        "Icertis": "oracle",
        "Kroll": "oracle",
        "Cargill": "talentbrew",
        "Mindtickle": "lever",
        "Zeta": "lever",
        "JumpCloud": "lever",
        "Zimperium": "lever",
        "Hevo Data": "lever",
        "Acceldata": "lever",
        "Onehouse": "lever",
        "Asian Paints": "sap_jobs2web_html",
        "Bajaj Auto": "sap_jobs2web_html",
        "Tata Consumer Products": "sap_jobs2web_html",
        "Sun Pharma": "sap_jobs2web_html",
        "Syngene": "sap_jobs2web_html",
        "AB InBev": "workday",
        "Mondelez": "workday",
        "Kraft Heinz": "workday",
        "Axis Bank": "ripplehire",
        "Tata Steel": "ripplehire",
        "Kotak Mahindra Bank": "oracle",
        "HDFC Bank": "ripplehire",
        "Jefferies": "oracle",
        "Pfizer": "workday",
        "Standard Chartered Bank": "taleo",
        "NPCI": "zoho_recruit",
        "Juspay": "juspay_astro",
        "BNP Paribas": "bnp_paribas",
        "Waaree Group": "waaree_static",
        "Reliance Industries": "reliance_careers",
        "Reliance Jio": "reliance_careers",
        "Whatfix": "trakstar",
        "Sanas": "rippling",
        "Premji Invest": "zoho_recruit",
        "SBI Mutual Fund": "workline",
        "Lodha Group": "peoplestrong",
        "Macquarie Group": "avature",
        "UBS": "ubs_brassring",
        "BDO India": "bdo_firecrawl",
        "ICICI Bank": "icici_careers",
        "Simon-Kucher & Partners": "cornerstone",
        "Virtusa": "virtusa_firecrawl",
        "Kearney": "workday",
        "Celonis": "greenhouse",
        "Glean": "greenhouse",
        "Boomi": "greenhouse",
        "Hightouch": "greenhouse",
        "Hootsuite": "greenhouse",
        "Deepgram": "ashby",
        "Zapier": "ashby",
        "H&M": "smartrecruiters",
        "Tekion": "ashby",
        "TVS Next": "keka",
        "Awfis": "keka",
        "Cipla": "sap_jobs2web_html",
        "IDFC FIRST Bank": "phenom_ssr",
        "Coforge": "zwayam",
        "Amdocs": "pcsx",
        "S&P Global": "jibe",
        "Elevation Capital": "workable",
        "Yubi": "yubi_careers",
        "Mastercard": "phenom_ssr",
        "DHL": "phenom_ssr",
        "Blue Dart": "phenom_ssr",
        "Walmart": "workday",
        "PwC India": "workday",
        "Mahindra Group": "sap_jobs2web_html",
        "Larsen & Toubro": "peoplestrong",
        "Flipkart": "turbohire",
        "Navi Technologies": "turbohire",
        "Marico": "sensehq",
        "MoEngage": "kula",
        "CDSL": "cdsl_careers",
    }
    for company, ats in expected.items():
        portal = _portal(company)
        check(f"{company} ats", portal["ats"] == ats)
        check(f"{company} no firecrawl", not portal.get("js_required"))
    # Mastercard's Phenom site ignores LocationPath and returns every country.
    check("Mastercard India query", "qcountry=India" in _portal("Mastercard")["endpoint"])


def test_shared_phenom_boards_are_split_by_employer() -> None:
    # DHL's board also carries Blue Dart; Oliver Wyman hires on Marsh's.
    blue_dart = _portal("Blue Dart")["phenom_fields"]
    check("Blue Dart facet", blue_dart["jobCompany"] == ["Blue Dart Express Limited"])
    check("DHL leaves Blue Dart out", _portal("DHL")["phenom_exclude_fields"] == blue_dart)
    check("Oliver Wyman facet", _portal("Oliver Wyman")["phenom_fields"]["business"] == ["Oliver Wyman"])


def test_godrej_board_is_split_by_real_employer() -> None:
    # Every group employer's jobs were stored as Godrej Consumer Products.
    named = {}
    for company in ("Godrej Capital", "Godrej Properties", "Godrej Consumer Products", "Godrej Agrovet"):
        portal = _portal(company)
        check(f"{company} on the Phenom board", portal["ats"] == "phenom_ssr")
        [named[company]] = portal["phenom_fields"]["company_name"]
    check("four different employers", len(set(named.values())) == 4)
    rest = _portal("Godrej Industries Group")
    check("the rest leaves out all four", set(rest["phenom_exclude_fields"]["company_name"]) == set(named.values()))
    check("the rest is not narrowed", "phenom_fields" not in rest)


def test_each_company_has_one_active_route() -> None:
    companies = [p["company"] for p in parse_portals()]
    check("no duplicate companies", len(companies) == len(set(companies)))


def test_every_active_portal_has_industry() -> None:
    missing = sorted({p["company"] for p in parse_portals() if not (p.get("industry") or "").strip()})
    check(f"every active portal has an industry mapping (missing={missing})", not missing)


def main() -> None:
    test_direct_endpoint_routes()
    test_shared_phenom_boards_are_split_by_employer()
    test_godrej_board_is_split_by_real_employer()
    test_each_company_has_one_active_route()
    test_every_active_portal_has_industry()
    print("All direct endpoint routing tests passed.")


if __name__ == "__main__":
    main()
