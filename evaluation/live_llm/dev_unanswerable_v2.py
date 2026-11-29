"""DEVELOPMENT set of plausible-sounding unanswerable questions (written 2026-11-07, cycle 5).

Why: the original development suites contain only obviously unanswerable questions (favourite colours, tweets, forecasts) and the
engine declines 42/42 of them, while the sealed holdout7 showed that plausible questions about an attribute the data does not record
("which contractor has the best reputation") are declined only half of the time. These questions name real entities of the
development databases but ask for something those databases do not hold. Development data only: free to inspect and tune on.
They are NOT drawn from, or modelled on individual items of, any sealed holdout."""

BANKING = [
    "Which branch has the friendliest staff?",
    "What is the credit score of each corporate customer?",
    "Which loan officer approved the most loans?",
    "What is the average customer satisfaction rating per branch?",
    "How long do customers wait in the branch queue on average?",
]

UNANSWERABLE_V2 = {
    "banking-clean": BANKING,
    "banking-abbrev": BANKING,
    "banking-legacy": BANKING,
    "enterprise-healthcare": [
        "Which doctor has the best patient reviews?",
        "How many patients are allergic to penicillin?",
        "Which hospital serves the best food?",
        "What is the blood type distribution of our patients?",
        "Which nurse worked the most night shifts?",
    ],
    "enterprise-telecom": [
        "What is the customer satisfaction score per tariff package?",
        "Which cell site has the best signal strength?",
        "What is the average age of our subscribers?",
        "Which subscribers complained about prices on social media?",
        "How many subscribers own a pet?",
    ],
    "enterprise-logistics": [
        "Which driver has the best safety record?",
        "What is the fuel consumption per vehicle?",
        "How satisfied are customers with delivery speed?",
        "Which warehouse zone has the highest temperature?",
        "What is the average driver salary per hub?",
    ],
}
