"""Read-only connection check for the configured EspoCRM instance."""
from .crm import EspoCRM, CRMUnavailable, settings


def main():
    cfg=settings()
    try:
        api=EspoCRM(cfg.get("MVP_CRM_URL",""), cfg.get("MVP_CRM_API_KEY",""),
                    [x.strip() for x in cfg.get("MVP_CRM_TEST_DEAL_IDS","").split(",") if x.strip()])
        deals=api.deals()
    except (ValueError, CRMUnavailable):
        print("CRM API connection failed. Check URL, API key, permissions and test opportunity IDs.")
        return 1
    print(f"CRM API read succeeded: {len(deals)} configured test opportunities. No notes written.")
    for d in deals:
        print(d["id"], d["name"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
