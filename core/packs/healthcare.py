KEY, TITLE, STATUS = "healthcare", "Healthcare vocabulary pack", "vocabulary-only"
GLOSSARY = """
patient|entity|a person receiving healthcare|person encounter admission stay
encounter|document|a contact between a patient and a provider|visit admission episode
visit|document|a patient attendance|encounter
admission|document|a patient's entry to a care facility|encounter stay
episode|document|a period of care|encounter
stay|document|a period in a care facility|admission ward
provider|entity|a clinician or organisation delivering care|physician doctor clinician
physician|entity|a medical doctor|provider clinician
doctor|entity|a medical practitioner|provider physician
clinician|entity|a health professional providing care|provider doctor nurse
nurse|entity|a nursing professional|clinician
ward|reference|a hospital unit where patients stay|bed department
diagnosis|log|the identification of a condition|icd condition encounter code rank primary
icd|reference|international classification of diseases codes|diagnosis
condition|log|a health problem|diagnosis
medication|document|a drug prescribed or given|prescription drug dose
prescription|document|an order for a drug|medication drug
drug|reference|a medicinal substance|medication
dose|log|an amount of medicine|medication
lab|log|laboratory testing|result specimen
specimen|log|a sample taken for testing|lab
procedure|document|a medical or surgical intervention|treatment surgery
treatment|document|care given to a patient|procedure
surgery|document|an operation|procedure
appointment|schedule|a booked patient visit|schedule visit
"""
GLOSSARY += """
hospital|reference|a facility providing medical treatment|bed ward department facility clinic
clinic|reference|an outpatient medical facility|hospital department
department|reference|an organisational unit of a hospital|ward specialty unit
bed|reference|a hospital bed|ward admission
discharge|log|release of a patient from care|admission stay encounter
result|log|the outcome of a laboratory or clinical test|test abnormal value specimen lab
laboratory|log|clinical tests on specimens|lab result test specimen
test|log|a clinical examination producing a result|result lab specimen
claim|document|a request to a payer for reimbursement of care|payer billed paid denied reimbursement
payer|entity|an insurer or party paying for care|insurer plan claim coverage
insurer|entity|a company paying claims|payer
charge|document|an amount billed for a service delivered to a patient|billing revenue encounter
billing|document|charges raised for care|charge invoice claim
allergy|log|a recorded adverse reaction|patient
vital|log|a vital-sign measurement|observation patient
immunization|log|a vaccination given|patient
referral|document|a request for another provider to see a patient|provider
order|document|a clinical order|prescription test
pharmacy|reference|a dispensing unit|medication drug
dispense|log|medication handed out|prescription pharmacy
formulary|reference|a list of approved medications|drug medication
practitioner|entity|a licensed health professional|provider physician
specimen|log|a sample taken for testing|lab result
symptom|log|a reported sign of illness|diagnosis
"""
GLOSSARY = GLOSSARY.replace("patient|entity|a person receiving healthcare|person encounter admission stay",
                            "patient|entity|a person receiving healthcare|person encounter admission stay birth dob gender sex mrn medical record")
GLOSSARY = GLOSSARY.replace("provider|entity|a clinician or organisation delivering care|physician doctor clinician",
                            "provider|entity|a clinician or organisation delivering care|physician doctor clinician licence license npi specialty department")
ABBREVIATIONS = """
dx|diagnosis
px|procedure
rx|prescription
hx|history
tx|treatment
adt|admission discharge transfer
icd|diagnosis code
cpt|procedure code
los|length of stay
mrn|medical record number
npi|provider identifier
er|emergency
ed|emergency department
ip|inpatient
op|outpatient
loinc|laboratory test code
atc|drug classification
"""
GLOSSARY += """
payer|entity|an insurer or plan that pays for care|insurance insurer plan claim
payor|entity|an insurer or plan that pays for care|payer insurance
formulary|reference|the list of approved medications|drug medication
specimen|entity|a sample taken for laboratory testing|sample lab accession test
sample|entity|material collected for testing|specimen
accession|document|registration of a specimen in the laboratory|specimen lab
analyte|reference|a substance measured by a test|test result
panel|reference|a group of laboratory tests ordered together|test order
result|log|the outcome of a test or examination|test observation value
observation|log|a measured or observed value|result vital
vital|log|a vital-sign measurement|observation
referral|document|a request to another provider|provider appointment
triage|log|initial assessment of urgency|admission emergency
bed|reference|a place for an inpatient|ward stay
ward|reference|a hospital unit with beds|bed department
discharge|log|the end of an inpatient stay|admission stay
icd|reference|international classification of diseases code|diagnosis
cpt|reference|procedure code|procedure
charge|document|an amount billed for a service|claim billing
"""
ABBREVIATIONS += """
spec|specimen
acc|accession
rslt|result
obs|observation
ref|reference; referral
"""
GLOSSARY += """
facility|entity|a hospital, clinic or other site of care|hospital clinic bed ward department site
hospital|entity|an institution providing inpatient care|facility ward bed
clinic|entity|an outpatient care site|facility provider
"""
