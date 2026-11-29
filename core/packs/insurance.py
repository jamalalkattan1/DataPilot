KEY, TITLE, STATUS = "insurance", "Insurance vocabulary pack", "vocabulary-only"
GLOSSARY = """
policy|document|an insurance contract between insurer and insured|cover premium insured
policyholder|entity|the person who owns an insurance policy|insured customer
insured|entity|the person or asset covered by a policy|policyholder policy client customer party person
cover|reference|the risks and limits an insurance plan protects|plan policy product
coverage|reference|the risks and limits an insurance plan protects|cover plan
premium|document|the price paid for insurance cover|billing policy
claim|document|a request for payment under a policy after a loss|loss payout adjuster
loss|log|damage or harm that may be claimed for|claim event incident
payout|document|money paid to settle a claim|claim payment
adjuster|entity|a person who assesses and settles claims|claim assessor handler employee staff
assessor|entity|a person who evaluates losses|adjuster
underwriting|log|assessing and pricing risk|policy risk
underwriter|entity|a person who accepts risk|policy
reinsurance|config|insurance bought by an insurer to share risk|treaty ceded
treaty|config|a reinsurance agreement|reinsurance
beneficiary|entity|the person who receives a policy benefit|policy claim
endorsement|document|a change made to a policy|policy
lapse|log|termination of a policy for non-payment|policy premium
"""
GLOSSARY += """
endorsement|document|a change made to an insurance policy|policy amendment change
premium|document|the price paid for insurance cover|policy amount
cover|reference|the protection provided by a policy|policy coverage
coverage|reference|the risks a policy protects against|policy cover
underwriting|log|assessment of risk before cover|policy risk
producer|entity|an agent or broker who sells policies|agent commission broker
lapse|log|termination of a policy for non-payment|policy
reserve|document|money set aside for expected claim payments|claim
subrogation|document|recovering a paid claim from a third party|claim recovery
workers|entity|employees covered by workers' compensation|claim employee
"""
