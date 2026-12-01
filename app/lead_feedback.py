"""
app/lead_feedback.py — Google's "Rate this lead" survey: the allowed answers,
a suggested rating drawn from our own analysis, and validation of what a person
chose before it is sent with ads_api.provide_lead_feedback.

The suggestion is only a starting point. A rating goes to Google, feeds its lead
quality and bonus-credit decisions, and may not be changeable afterwards, so it
is only ever sent by a person clicking "Send to Google" on the lead page.

Enum values are from google/ads/googleads/v26 (LocalServicesLeadSurveyAnswer,
...SurveySatisfiedReason, ...SurveyDissatisfiedReason, ...CreditIssuanceDecision).
"""

import json
from typing import Optional

ANSWERS = {
    "VERY_SATISFIED":    "Very satisfied",
    "SATISFIED":         "Satisfied",
    "NEUTRAL":           "Neutral",
    "DISSATISFIED":      "Dissatisfied",
    "VERY_DISSATISFIED": "Very dissatisfied",
}
SATISFIED_ANSWERS = ("VERY_SATISFIED", "SATISFIED")
DISSATISFIED_ANSWERS = ("DISSATISFIED", "VERY_DISSATISFIED")

SATISFIED_REASONS = {
    "BOOKED_CUSTOMER":        "Booked as a customer",
    "LIKELY_BOOKED_CUSTOMER": "Likely to book soon",
    "SERVICE_RELATED":        "Related to services we offer",
    "HIGH_VALUE_SERVICE":     "High-value service",
    "OTHER_SATISFIED_REASON": "Other (explain in comment)",
}
DISSATISFIED_REASONS = {
    "SPAM":                      "Spam (bot, silent call, scam)",
    "SOLICITATION":              "Solicitation (job seeker, selling something)",
    "GEO_MISMATCH":              "Outside our service area",
    "JOB_TYPE_MISMATCH":         "Service we don't offer",
    "NOT_READY_TO_BOOK":         "Not ready to book",
    "DUPLICATE":                 "Duplicate (contacted us more than once)",
    "OTHER_DISSATISFIED_REASON": "Other (explain in comment)",
}
OTHER_REASONS = ("OTHER_SATISFIED_REASON", "OTHER_DISSATISFIED_REASON")

CREDIT_DECISIONS = {
    "SUCCESS_NOT_REACHED_THRESHOLD": "Bonus credit issued",
    "SUCCESS_REACHED_THRESHOLD":     "Bonus credit issued (bonus credit cap now reached)",
    "FAIL_OVER_THRESHOLD":           "No bonus credit: account is over the bonus credit cap",
    "FAIL_NOT_ELIGIBLE":             "No bonus credit: lead not eligible",
    "UNSPECIFIED":                   "Google gave no credit decision",
    "UNKNOWN":                       "Google gave no credit decision",
}

MAX_COMMENT = 500
SPAM_THRESHOLD = 70


def suggest(lead: dict) -> Optional[dict]:
    """
    A suggested {answer, reason, comment, why} from the lead's analysis, or None
    when there's nothing to go on (not analysed yet, missed call with no spam
    signal). `why` is shown to the person reviewing it.
    """
    try:
        ad = json.loads(lead.get("analysis_json") or "{}")
    except Exception:
        ad = {}
    spam = lead.get("spam_score")
    score = lead.get("qualification_score")
    spam_type = ad.get("spam_type")

    if isinstance(spam, (int, float)) and spam >= SPAM_THRESHOLD:
        if spam_type == "solicitor":
            return {"answer": "VERY_DISSATISFIED", "reason": "SOLICITATION", "comment": "",
                    "why": f"Spam risk {spam}/100: caller was selling to the business."}
        if spam_type in ("wrong_number", "wrong_contact"):
            return {"answer": "VERY_DISSATISFIED", "reason": "OTHER_DISSATISFIED_REASON",
                    "comment": "Caller reached the wrong number / wrong business.",
                    "why": f"Spam risk {spam}/100: wrong number."}
        return {"answer": "VERY_DISSATISFIED", "reason": "SPAM", "comment": "",
                "why": f"Spam risk {spam}/100" + (f" ({spam_type.replace('_', ' ')})." if spam_type else ".")}

    if not isinstance(score, int):
        return None
    if score >= 5:
        return {"answer": "VERY_SATISFIED", "reason": "LIKELY_BOOKED_CUSTOMER", "comment": "",
                "why": "Lead score 5/5: ready to book. Change to 'Booked as a customer' if they booked."}
    if score == 4:
        return {"answer": "SATISFIED", "reason": "SERVICE_RELATED", "comment": "",
                "why": "Lead score 4/5: genuine request for a service the business offers."}
    if score == 3:
        return {"answer": "NEUTRAL", "reason": None, "comment": "", "why": "Lead score 3/5."}
    if score == 2:
        return {"answer": "DISSATISFIED", "reason": "NOT_READY_TO_BOOK", "comment": "",
                "why": "Lead score 2/5. Check the reason: wrong service or area fits some leads better."}
    reason_text = (lead.get("qualification_reason") or "").strip()[:MAX_COMMENT]
    return {"answer": "VERY_DISSATISFIED", "reason": "OTHER_DISSATISFIED_REASON",
            "comment": reason_text or "Not a usable lead.",
            "why": "Lead score 1/5 without a clear spam signal. Pick a specific reason if one fits."}


def validate(answer: str, reason: Optional[str], comment: Optional[str]) -> tuple[str, Optional[str], Optional[str]]:
    """Check a person's choice; returns the cleaned (answer, reason, comment) or raises ValueError."""
    answer = (answer or "").strip().upper()
    reason = (reason or "").strip().upper() or None
    comment = (comment or "").strip() or None
    if answer not in ANSWERS:
        raise ValueError("Choose a rating.")
    if answer == "NEUTRAL":
        if reason:
            raise ValueError("A Neutral rating takes no reason.")
        return answer, None, None
    allowed = SATISFIED_REASONS if answer in SATISFIED_ANSWERS else DISSATISFIED_REASONS
    if reason and reason not in allowed:
        raise ValueError("That reason doesn't match the rating.")
    if comment and not reason:
        raise ValueError("A comment needs a reason.")
    if reason in OTHER_REASONS and not comment:
        raise ValueError("'Other' needs a comment explaining it.")
    if comment and len(comment) > MAX_COMMENT:
        raise ValueError(f"Keep the comment under {MAX_COMMENT} characters.")
    return answer, reason, comment
