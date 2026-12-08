from urllib.parse import quote_plus

# Verified Wisconsin county tax/land records and GIS portals.
# Use "{pin}" in tax_url when the portal supports direct parcel lookup.
COUNTY_PORTALS: dict[str, dict[str, str]] = {
    "douglas": {
        "tax_url": "https://gcs.douglascountywi.org/gcswebportal/search.aspx?parcelnumber={pin}",
        "tax_fallback": "https://gcs.douglascountywi.org/gcswebportal/search.aspx",
        "gis_url": "https://www.douglascountywi.gov/406/GIS-Mapping",
    },
    "ashland": {
        "tax_url": "https://pp-ashland-co-wi-fb.app.landnav.com/Login",
        "gis_url": "https://experience.arcgis.com/experience/61405568ac9b48d285ae0cd5ff5379c8",
    },
    "sawyer": {
        "tax_url": "https://www.sawyercounty.gov/232/Property-Tax-Search",
        "gis_url": "https://www.sawyercounty.gov/507/Portals-to-Land-Records-GIS-and-Document",
    },
    "marinette": {
        "tax_url": "https://ascent.marinettecountywi.gov/LandRecords/PropertyListing/RealEstateTaxParcel/DetailByMuniCodeParcelNumber?parcelNumber={pin}",
        "tax_fallback": "https://ascent.marinettecountywi.gov/LandRecords/PropertyListing/RealEstateTaxParcel",
        "gis_url": "https://mcgis.marinettecounty.com/Integrator/Default.aspx?server=mapguide&site=d7b0682e-4f11-4ed1-8f24-5a769daef1c1&user=Public",
    },
    "forest": {
        "tax_url": "https://pp-forest-co-wi-fb.app.landnav.com/Login",
        "gis_url": "https://www.arcgis.com/apps/webappviewer/index.html?id=f85ef9026f9a48af8a4ca1e722c10d5b",
    },
    "chippewa": {
        "tax_url": "https://pp-chippewa-co-wi-fb.app.landnav.com/Login",
        "gis_url": "https://mapping.chippewacountywi.gov/",
    },
    "marathon": {
        "tax_url": "https://ascent.co.marathon.wi.us/AscentLandRecords/PropertyListing/RealEstateTaxParcel/DetailByMuniCodeParcelNumber?parcelNumber={pin}",
        "tax_fallback": "https://www.marathoncounty.gov/services/online-records",
        "gis_url": "https://www.marathoncounty.gov/services/online-records",
    },
    "monroe": {
        "tax_url": "https://pp-monroe-co-wi-fb.app.landnav.com/Login",
        "gis_url": "https://www.co.monroe.wi.us/departments/land-information-office",
    },
    "waukesha": {
        "tax_url": "https://tax.waukeshacounty.gov/",
        "gis_url": "https://tax.waukeshacounty.gov/",
    },
    "marquette": {
        "tax_url": "https://pp-marquette-co-wi-fb.app.landnav.com/Login",
        "gis_url": "https://www.marquettecountywi.gov/land-information-gis/",
    },
    "price": {
        "tax_url": "https://www.co.price.wi.us/255/Price-County-GIS",
        "gis_url": "https://www.co.price.wi.us/255/Price-County-GIS",
    },
    "calumet": {
        "tax_url": "https://ascent.co.calumet.wi.us/LandRecords/PropertyListing/RealEstateTaxParcel",
        "gis_url": "https://www.co.calumet.wi.us/203/Land-Information-GIS-Maps",
    },
    "grant": {
        "tax_url": "https://landrecords.co.grant.wi.gov/GCSWebPortal/Search.aspx?parcelnumber={pin}",
        "tax_fallback": "https://landrecords.co.grant.wi.gov/GCSWebPortal/Search.aspx",
        "gis_url": "https://gcarcgis.co.grant.wi.gov/portal/apps/experiencebuilder/experience?id=0c3eb8665df945b595ff996c2fe1693f",
    },
    "eau claire": {
        "tax_url": "https://ascent.eauclairecounty.gov/LandRecords/",
        "gis_url": "https://www.arcgis.com/home/item.html?id=cc3637dc195140949ed404d4f0e28cdb",
    },
    "washington": {
        "tax_url": "https://landrecords.washcowisco.gov/LandRecords/PropertyListing/RealEstateTaxParcel",
        "gis_url": "https://maps.washcowisco.gov/apps/washcogis",
    },
    "winnebago": {
        "tax_url": "https://ascent.co.winnebago.wi.us/LandRecords",
        "gis_url": "https://wcgis3.co.winnebago.wi.us/parcelviewer/",
    },
}

WI_STATEWIDE_PARCEL_VIEWER = "https://www.arcgis.com/home/item.html?id=5ccde00cf198452e839b09f7897f51cb"


def get_portal_links(
    county: str | None,
    parcel_id: str | None,
    lat: float | None = None,
    lon: float | None = None,
) -> list[dict[str, str]]:
    links: list[dict[str, str]] = []
    key = (county or "").strip().lower()
    pin = (parcel_id or "").strip()
    cfg = COUNTY_PORTALS.get(key)

    if cfg:
        tax_tpl = cfg.get("tax_url", "")
        if "{pin}" in tax_tpl:
            tax_url = tax_tpl.format(pin=quote_plus(pin)) if pin else cfg.get("tax_fallback", "")
        else:
            tax_url = tax_tpl
        if tax_url:
            links.append({"label": "County Tax Record", "url": tax_url})

        gis_url = cfg.get("gis_url", "")
        if gis_url and gis_url != tax_url:
            links.append({"label": "County GIS", "url": gis_url})
    elif key:
        links.append({"label": "WI Statewide Parcels", "url": WI_STATEWIDE_PARCEL_VIEWER})

    if lat is not None and lon is not None:
        links.append(
            {
                "label": "WI DNR Water",
                "url": f"https://dnrmaps.wi.gov/H5/?Viewer=SWDV&run=ZoomToLatLon&lat={lat:.6f}&lon={lon:.6f}&scale=6000",
            }
        )

    return links
