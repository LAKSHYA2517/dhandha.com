from fastapi import APIRouter, Depends

from app.core.deps import CurrentUser, get_current_user
from app.models.company import Company
from app.core.mock_sellers import MOCK_SELLERS
from app.core.rci_engine import calculate_rci
from app.schemas.match import MatchRequest, SellerMatch

router = APIRouter(prefix="/api/match", tags=["match"])


@router.get("")
async def get_partner_matches(current_user: CurrentUser = Depends(get_current_user)):
    """Return persisted companies in the shape consumed by the web demo.

    The original React screen pre-dated the mock-seller POST endpoint. Using
    actual companies makes its explanation links valid as well, including the
    vendors created by ``seed_demo_marketplace.py``.
    """
    my_company = await Company.find_one(Company.user_id == current_user.id)
    companies = await Company.find_all().to_list()
    matches = []

    for company in companies:
        if company.user_id == current_user.id:
            continue
        rci_score = company.current_rci_score or company.rci_score or 0
        if rci_score <= 0:
            continue

        compatibility = rci_score
        if my_company:
            if my_company.industry == company.industry:
                compatibility += 8
            if my_company.trade_category == company.trade_category:
                compatibility += 7
        matches.append({
            "companyId": str(company.id),
            "name": company.name,
            "country": company.country,
            "industry": company.industry,
            "rciScore": rci_score,
            "compatibilityScore": round(min(100, compatibility), 1),
            "complianceStatus": company.compliance_status,
        })

    matches.sort(key=lambda item: item["compatibilityScore"], reverse=True)
    return {
        "success": True,
        "myCompany": (
            {"name": my_company.name, "rciScore": my_company.current_rci_score or my_company.rci_score or 0}
            if my_company else None
        ),
        "matches": matches,
    }


@router.post("", response_model=list[SellerMatch])
async def match_sellers(payload: MatchRequest, current_user: CurrentUser = Depends(get_current_user)):
    matches = []
    for seller in MOCK_SELLERS:
        subcomponents = seller["subcomponents"]
        result = calculate_rci(subcomponents)
        dc = subcomponents.core.DC

        if result.rci_score >= payload.min_rci and dc >= payload.min_dc:
            matches.append(SellerMatch(
                seller_id=seller["seller_id"],
                name=seller["name"],
                rci_score=result.rci_score,
                dc=dc,
            ))

    return matches
