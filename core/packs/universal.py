KEY, TITLE, STATUS = "universal", "Universal business vocabulary", "evaluated"
GLOSSARY = """
customer|entity|a person or organisation that buys or holds services|client party account buyer
client|entity|a customer or served party|customer party
party|entity|a person or organisation taking part in business activity (customer, counterparty, supplier)|customer counterparty participant
person|entity|an individual human|party individual
user|entity|a person using the system or service|account member
member|entity|a person enrolled in a programme or organisation|customer user
employee|entity|a member of staff of the organisation|staff worker personnel
staff|entity|employees of the organisation|employee worker
supplier|entity|a vendor providing goods or services|vendor procurement
vendor|entity|a supplier|supplier procurement
product|entity|a good or service that is offered|item article sku
item|entity|a single product or article|product article
article|entity|a product or catalogue item|product item
material|entity|a raw or purchased input used to make products|part component stock uom unit measure cost bom
asset|entity|a resource owned or controlled by the organisation|equipment
location|reference|a place such as a site, depot, store or office|site branch office
site|reference|a physical place of operation|location facility
branch|reference|an office or outlet of the organisation|office location agency
office|reference|a working location of the organisation|branch location
store|reference|a retail outlet|shop outlet branch
shop|reference|a retail outlet|store outlet
region|reference|a geographic or administrative area|zone area territory
zone|reference|a geographic or administrative area|region area
country|reference|a nation used for classification|region
department|reference|an organisational unit|unit division team
unit|reference|an organisational or measurement unit|department
category|reference|a classification group|group class type
type|reference|a classification code list|category class kind
status|reference|a lifecycle state code list|state
code|reference|a coded value list|lookup reference
lookup|reference|a reference list of coded values|code reference
reference|reference|a reference list|lookup code
catalog|reference|a list of offered items|product list
dimension|reference|a descriptive analytic dimension|lookup
plan|reference|a defined offering or schedule of terms and prices|tariff package product
tariff|reference|a price list or rate schedule|price plan rate
price|reference|the charge for an item or service|tariff cost rate
rate|reference|a price, percentage or conversion factor per unit|price tariff
fee|reference|a charge for a service|charge price tariff
order|document|a request to buy, sell, make or do something|request purchase
purchase|document|a buying document or activity|order procurement
sale|document|a selling transaction|order transaction receipt
invoice|document|a bill requesting payment for goods or services|bill receivable payment
bill|document|a request for payment|invoice
receipt|document|proof of payment or goods received|payment sale
payment|document|a transfer of money in settlement of an obligation|settlement transfer remittance
transaction|document|a recorded business event that changes a position|event posting entry
transfer|document|a movement of money or goods from one place or party to another|payment movement from to source destination beneficiary debit credit execution
refund|document|a return of money previously paid|reversal return credit
return|document|goods or money handed back|refund
claim|document|a request for payment or compensation|case
request|document|an asked-for action or service|order ticket
ticket|document|a tracked support or work request|case incident request
case|document|a tracked matter or investigation|ticket claim
incident|log|an unplanned event or fault|event outage ticket
fault|log|a defect or failure|incident outage
alert|log|a generated warning requiring attention|notification hit screening
event|log|something that happened at a point in time|activity record
activity|log|actions or occurrences recorded over time|event log
log|log|a chronological record of events|history audit
history|log|past states or events of a record|log audit archive
audit|log|a record of who did what for oversight|log trail
ping|log|a periodic signal or position report|tracking event
scan|log|a recorded reading or capture|event tracking
tracking|log|following the progress or location of something|event shipment
message|log|a communication between parties|note comment
note|log|free-text comment attached to a record|comment message
comment|log|free-text remark|note
batch|document|a group of items processed together|run group
run|log|one execution of a process or job|batch job
job|log|a unit of scheduled processing work|run task
task|document|a unit of work to be done|job activity
schedule|schedule|planned future dates and amounts|plan calendar installment
calendar|schedule|a set of dates|schedule
installment|schedule|one scheduled part of a repayment|schedule repayment emi
instalment|schedule|one scheduled part of a repayment|schedule repayment
snapshot|snapshot|the state of something at a point in time|balance position level
level|snapshot|a quantity on hand at a point in time|stock inventory
stock|snapshot|goods held in inventory|inventory level
inventory|snapshot|goods held for use or sale|stock level
balance|snapshot|an amount held or owed at a point in time|position snapshot
position|snapshot|an exposure or holding at a point in time|balance snapshot
summary|snapshot|aggregated figures over a period|report rollup
report|snapshot|a presentation of aggregated data|summary
rollup|snapshot|pre-aggregated totals|summary
monthly|snapshot|aggregated by month|summary period
daily|snapshot|aggregated or recorded by day|summary
fact|snapshot|a measured analytic record|dimension measure
line|document|one line item of a document such as an order or invoice|item detail order
hit|log|a match found by a search or screening|match alert
link|link|an association between two kinds of record|bridge mapping
bridge|link|an association table between two entities|link mapping
mapping|link|a translation between two sets of identifiers|link xref
xref|link|a cross-reference between records or systems|mapping link
member|link|a record belonging to a group|group batch
assignment|link|the allocation of one thing to another|link allocation
allocation|link|an assignment of resource or amount|assignment
rule|config|a configured condition or policy|policy setting
policy|config|a rule set governing behaviour|rule
setting|config|a configuration value|parameter
parameter|config|a configuration value|setting
config|config|configuration data|setting
role|config|a named set of permissions|permission
permission|config|an allowed action|role
tmp|staging|temporary working data|staging scratch
temp|staging|temporary working data|staging scratch
temporary|staging|temporary working data|staging
stg|staging|an intermediate loading area|staging etl
staging|staging|an intermediate loading area|etl load
scratch|staging|disposable working data|temporary
work|staging|intermediate working data|staging
etl|log|extract-transform-load processing records|job load staging
load|staging|data being loaded from a source|etl staging
archive|log|retired historical records|history
backup|staging|a copy kept for recovery|archive
remap|link|a translation of old identifiers to new ones|mapping
"""
GLOSSARY += """
account|entity|a record of a relationship under which services, money or goods are tracked|customer balance holder billing
agent|entity|a person acting on behalf of the organisation or a customer|staff broker representative employee
applicant|entity|a person applying for something|application candidate
broker|entity|an intermediary arranging deals|agent
buyer|entity|a party that purchases|customer purchase
contact|entity|a person to communicate with|address phone email person
contractor|entity|an external worker or firm under contract|supplier vendor
dealer|entity|a reseller|agent partner
guest|entity|a visiting customer|visitor booking stay
holder|entity|a party that holds or owns something|owner joint primary account card
owner|entity|a party that owns something|holder
manager|entity|a person who manages others or a function|employee staff
operator|entity|a person or firm operating equipment or a service|staff
organisation|entity|an organisation: a company or institution, or an organisational unit of one (such as a department)|party company department unit
organization|entity|an organization: a company or institution, or an organizational unit of one (such as a department)|party company department unit
company|entity|a business organisation|organisation party
partner|entity|an associated business or person|party
passenger|entity|a person travelling|traveller booking
recipient|entity|a party receiving something|consignee receiver address
sender|entity|a party sending something|shipper origin
shipper|entity|a party sending goods|customer sender
consignee|entity|a party receiving goods|recipient
student|entity|a person enrolled for study|enrollment course
teacher|entity|a person who teaches|instructor staff
instructor|entity|a person who teaches|teacher
technician|entity|a person doing technical work|engineer staff
engineer|entity|a technical professional|technician staff
tenant|entity|a party renting property|lease
traveller|entity|a person travelling|passenger
visitor|entity|a person visiting|guest
worker|entity|a person doing work|employee staff
person|entity|an individual human|individual birth gender name
individual|entity|a single person|person
device|entity|a piece of equipment used by a customer or the organisation|equipment handset terminal model serial
equipment|entity|machines or devices|asset device
machine|entity|a mechanical or electronic device|equipment asset
meter|entity|a device measuring consumption|reading usage
property|entity|real estate or a building|asset address
room|entity|a space in a building|booking floor
building|entity|a physical structure|site facility
address|reference|a postal or physical location|city street zip postal country location
city|reference|a town or urban area|address country
area|reference|a geographic or functional area|region zone
channel|reference|the route through which business arrives|source medium
class|reference|a classification group|category type
classification|reference|a scheme of classes|category
currency|reference|a monetary unit used to express amounts|code rate exchange decimal
facility|reference|a site or building used for operations|site hospital plant bed ward capacity building
grade|reference|a ranking level|level rating
group|reference|a set of related records|category class
language|reference|a spoken or written language|locale
market|reference|a commercial area or segment|segment region
port|reference|a harbour, airport or network port|location terminal
priority|reference|an urgency ranking|severity level
segment|reference|a subdivision of customers or markets|class group market
sector|reference|an industry or economic area|segment
service|reference|an offered service or service level|product plan class level
source|reference|the origin of data or business|channel origin
station|reference|a fixed facility for a function|site location
territory|reference|a geographic area of responsibility|region zone
center|reference|a facility for a function|centre hub facility
centre|reference|a facility for a function|center hub facility
terminal|reference|a point of service or transport terminal|site device
specialty|reference|a field of specialisation|department
speciality|reference|a field of specialisation|department
model|reference|a product model or design|device type
brand|reference|a product brand|product
calendar|schedule|a set of dates|schedule
adjustment|document|a correction to an amount|correction credit debit
application|document|a formal request for a service|applicant request
approval|document|an authorisation decision|request
attempt|log|one try at doing something|outcome result delivery
booking|document|a reservation of a service, seat or room|reservation slot
reservation|document|a booking held for a party|booking
cancellation|document|the cancelling of an order or service|cancel
charge|document|an amount billed for a service|fee billing amount invoice
contract|document|a binding agreement|agreement
agreement|document|a binding arrangement between parties|contract
complaint|document|an expressed dissatisfaction|ticket case
declaration|document|a formal statement of goods or facts|customs value clearance
delivery|log|the handover of goods or services|shipment attempt outcome
deposit|document|money placed with an institution|account
entry|document|a single recorded item|record line
error|log|a failure or mistake|exception
exception|log|a case that deviates from the expected|break mismatch error
estimate|document|an approximate calculation|quote
expense|document|money spent|cost
forecast|snapshot|a predicted future value|plan
issue|document|a problem or the act of issuing|ticket
measurement|log|a measured value|reading result
movement|log|a change in place or quantity|transfer event
notification|log|a sent notice|alert message
observation|log|a recorded measurement or finding|result
offer|document|a proposal made to a customer|quote promotion
outcome|reference|the result of an attempt or process|result status
payout|document|money paid out|payment claim
quote|document|a price offer|estimate
reading|log|a recorded meter or sensor value|meter usage
record|document|a stored item of information|entry
registration|document|an enrolment in a register|register
register|reference|an official list of entries|registry
registry|reference|an official list of entries|register
renewal|document|the extension of a contract or service|contract
rental|document|a hire of goods or property|lease
repair|document|a fix of a fault|maintenance
result|log|the outcome of a test or process|test value outcome abnormal
review|document|an evaluation|rating
reward|document|a benefit granted|loyalty
sample|log|a taken specimen or subset|test
score|snapshot|a numeric rating|rating
shift|schedule|a period of work|roster
signal|log|a transmitted indicator|event
submission|document|something submitted|claim application
survey|document|a set of questions answered|response
test|log|an examination or check producing a result|result sample
upgrade|document|an improvement to a higher level|change
valuation|snapshot|an assessed value|value price
visit|document|an occasion of attending|encounter appointment
withdrawal|document|money taken out|debit
voice|log|spoken telephone traffic|call minute duration
data|log|information or data traffic|usage
piece|document|a single physical item of a consignment|parcel package weight shipment waybill sequence
package|document|a wrapped item or a bundle of services|parcel plan bundle
parcel|document|a packaged item sent|package shipment
bundle|reference|a combination of products or services sold together|package plan
statement|snapshot|a summary of balances or transactions for a period|balance period
break|log|a discrepancy found in reconciliation|exception mismatch reconciliation difference resolved
mismatch|log|a disagreement between two records|break exception
alarm|log|an automatic warning signal|alert event severity
outage|log|a loss of service|incident
roster|schedule|a list of people and their duties|shift schedule
slot|schedule|a reserved time period|appointment booking
timetable|schedule|planned times|schedule
period|reference|a span of time|calendar month
total|snapshot|an aggregated amount|summary
metric|snapshot|a measured indicator|kpi
kpi|snapshot|a key performance indicator|metric
statistic|snapshot|an aggregated measure|summary
trail|log|a chronological record|audit
trace|log|a recorded path of events|log
membership|link|belonging to a group|member group
association|link|a link between records|link
relation|link|a link between records|link
junction|link|a table linking two others|bridge
template|config|a reusable pattern|setting
threshold|config|a limit triggering action|limit rule
profile|config|a set of characteristics or settings|setting
option|config|a selectable choice|setting
header|document|the summary part of a multi-line document|detail line
detail|document|the line-level part of a document|header line
cost|reference|money spent to obtain something|expense price
value|snapshot|an amount or measured quantity|amount
amount|snapshot|a quantity of money|value
revenue|snapshot|income from sales|sales amount
tax|document|a compulsory levy|vat duty
vat|document|value added tax|tax
duty|document|a tax on imported goods|tax customs
customs|document|border control of imported/exported goods|declaration duty clearance import export
clearance|log|permission to proceed|customs release
transport|document|movement of goods or people|shipment trip
journey|document|a trip from one place to another|trip route
book|document|a record book or a reservation|register
"""
ABBREVIATIONS = """
dly|daily
mthly|monthly
xref|cross reference
xfer|transfer
xfr|transfer
recon|reconciliation
stmt|statement
excp|exception
sev|severity
evt|event
evnt|event
appt|appointment
info|information
"""
GLOSSARY += """
finance|snapshot|money management and accounting figures|financial statement ledger
financial|snapshot|relating to money and accounts|finance statement
trouble|document|a reported problem|ticket fault complaint
problem|document|a reported issue|ticket incident
service|reference|an offered service or service level|product plan class level sla
"""
GLOSSARY += """
instruction|document|an order to carry out an action such as a payment|transfer order execution standing
"""
GLOSSARY += """
commission|document|a fee paid to an agent or seller for business brought in|agent broker split percentage amount producer
split|link|a division of an amount between parties|commission share percentage
payroll|document|the process and records of paying employees|employee salary wage earning deduction pay run period
payslip|document|a statement of an employee's pay for a period|payroll employee earning deduction
earning|reference|a type of pay an employee receives|payroll deduction wage salary
deduction|reference|an amount withheld from pay|payroll earning tax
wage|document|payment for work|payroll salary employee
salary|document|fixed regular pay of an employee|payroll employee wage
reason|reference|a coded reason or cause|code cause description category
cause|reference|a coded cause of an event|reason failure root incident
outcome|reference|the result of a process or case|result status resolution
case|document|a matter tracked from opening to closure|dispute complaint claim ticket stage
complaint|document|a customer expression of dissatisfaction|case ticket customer
ticket|document|a tracked request or incident|case incident support
incident|log|an unplanned event affecting service|outage ticket fault cause
fault|log|a defect or failure|incident outage
inspection|document|an examination against a standard|inspector result finding
finding|log|an observation from an inspection or audit|inspection audit
appointment|schedule|a scheduled meeting or visit|visit booking calendar
booking|document|a reservation|appointment reservation
reservation|document|a booking of capacity|booking
route|reference|a planned path between locations|stop leg driver
region|reference|a geographic area|country zone territory
territory|reference|a sales or service area|region zone
country|reference|a nation|region currency
address|entity|a postal location|location postcode street city
location|reference|a place|address site
site|reference|a physical place of operation|location facility
facility|entity|a building or installation|site location
asset|entity|an item of value owned and tracked|equipment register
equipment|entity|physical machinery or devices|asset device maintenance
maintenance|document|work to keep equipment working|work order asset repair
repair|document|work to fix a fault|maintenance fault
crew|entity|a team of field workers|technician work order field
technician|entity|a field engineer|crew work order
field|reference|operations outside the office, or a data field|crew work
archive|staging|records retained after they stopped being current|history historic legacy prior
legacy|staging|records from an older system|archive historic
history|log|past states or events of a record|change audit version
change|log|an alteration to a record|history amendment audit
amendment|document|a change to an agreement|change endorsement history
renewal|document|the extension of an agreement for a new term|policy contract term
statement|document|a periodic summary sent to a customer|account balance cycle
cycle|schedule|a recurring period|billing statement period
period|reference|a time interval for reporting|month quarter year
calendar|reference|a list of dates and their attributes|holiday period
holiday|reference|a non-working day|calendar
tariff|reference|a published price list|rate plan price
fee|reference|a charge for a service|charge rate amount
charge|document|an amount billed for something|fee invoice amount
refund|document|money returned to a customer|return payment reversal
return|document|goods or money sent back|refund rma
adjustment|document|a correction to an amount|correction credit
correction|document|an entry that fixes an error|adjustment
batch|staging|a group of records processed together|file run load
file|staging|an exchanged data file|batch load record
load|staging|data loaded from another system|batch file import
run|log|one execution of a process or job|batch job schedule
job|log|a scheduled process|run batch schedule
interface|staging|an exchange of data between systems|file load
"""
