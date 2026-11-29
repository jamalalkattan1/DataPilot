KEY, TITLE, STATUS = "banking", "Banking Intelligence Pack", "evaluated"
GLOSSARY = """
account|entity|a customer's bank account: a money position held with the bank|balance deposit ledger holder
deposit|entity|money placed with a bank|account savings
savings|entity|an interest-bearing deposit account|account deposit
nostro|entity|a bank's own account held at a correspondent bank|correspondent account
vostro|entity|another bank's account held with this bank|correspondent account
correspondent|entity|a bank that provides services to another bank|nostro bank swift
counterparty|entity|the other party to a transaction or contract|party participant beneficiary
beneficiary|entity|the party that receives a payment or benefit|payee counterparty
payee|entity|the receiver of a payment|beneficiary
remitter|entity|the sender of a payment|payer originator
payer|entity|the party that pays|remitter debtor
debtor|entity|a party that owes money|payer borrower
creditor|entity|a party owed money|payee lender
borrower|entity|a party that has received a loan|loan debtor customer
obligor|entity|a party obliged to repay|borrower
guarantor|entity|a party that guarantees another's debt|collateral
holder|link|a party associated with an account|account joint party
signatory|link|a person authorised to sign on an account|holder
loan|entity|money lent to a borrower and repaid with interest|facility credit principal outstanding
facility|entity|a credit line or arrangement a bank makes available|limit loan credit
limit|entity|the maximum permitted exposure or amount|facility credit
credit|entity|lending or the amount lent|loan facility
mortgage|entity|a loan secured on property|loan collateral
collateral|entity|assets pledged as security for a loan|security pledge haircut
security|entity|an asset pledged or a tradable financial instrument|collateral instrument
pledge|entity|an asset given as security|collateral
haircut|config|a reduction applied to the value of collateral|collateral valuation
covenant|config|a condition a borrower must satisfy under a credit agreement|facility test compliance
margin|document|additional collateral demanded to cover exposure|collateral call exposure
exposure|snapshot|the amount at risk from a counterparty or position|limit risk
guarantee|document|a promise to pay if another party defaults|letter credit
lc|document|letter of credit, a bank's commitment to pay a beneficiary|trade guarantee
cheque|document|a written order to a bank to pay money|payment leaf
check|document|a written order to a bank to pay money|cheque
card|entity|a debit or credit payment card|account pan expiry limit debit credit cvv embossed issue plastic cardholder
atm|reference|a cash machine|terminal branch
terminal|reference|a point of sale or cash machine|atm pos
settlement|document|completion of a payment or trade by exchanging funds|payment clearing batch processing
clearing|document|the process of reconciling and confirming payments between banks|settlement ach
remittance|document|a sending of money|payment transfer
swift|reference|the interbank messaging network and its codes|bic correspondent
bic|reference|bank identifier code|swift bank
iban|reference|international bank account number|account
sanction|log|a restriction imposed on listed persons or countries|screening watchlist compliance
sanctions|log|restrictions on listed persons or countries|screening watchlist compliance
screening|log|checking parties or payments against watchlists|sanction alert compliance
watchlist|reference|a list of persons or entities subject to restrictions|sanction screening
aml|log|anti money laundering monitoring|alert compliance screening
kyc|log|know-your-customer identity verification|customer review compliance
compliance|log|checks that rules and regulations are met|kyc aml screening
posting|document|the entry of a transaction into the ledger|ledger journal entry
journal|document|a ledger entry recording debits and credits|ledger posting gl
ledger|snapshot|the book of accounts recording all financial entries|journal gl balance
gl|reference|general ledger|ledger chart
chart|reference|the chart of accounts listing ledger accounts|gl ledger
debit|document|an entry that increases assets or decreases liabilities|credit posting
interest|document|the cost of borrowing or reward for depositing money|rate loan
principal|snapshot|the original amount of a loan|loan outstanding
outstanding|snapshot|the amount still owed|loan principal exposure
maturity|schedule|the date an instrument or loan is due to end|loan deal
notional|snapshot|the face amount of a trade or contract|deal trade
deal|document|a treasury trade or contract|trade treasury notional
trade|document|a purchase or sale of a financial instrument|deal treasury
treasury|document|management of the bank's own funds and market trades|deal trade
fx|reference|foreign exchange|currency rate
currency|reference|a monetary unit|fx ccy
ccy|reference|currency|currency fx
exchange|reference|conversion between currencies or a marketplace|fx rate
fee|reference|a charge made by the bank for a service|tariff charge
tariff|reference|the bank's schedule of fees|fee price
branch|reference|a bank office|office agency
agency|reference|a bank branch office|branch
teller|entity|a bank counter employee|branch employee
statement|snapshot|a periodic record of account activity|account balance
reconciliation|log|matching two sets of records to confirm they agree|recon nostro statement
recon|log|reconciliation|reconciliation
dormant|config|an account with no activity|account status
overdraft|snapshot|a negative balance permitted on an account|account limit
emi|schedule|equated monthly instalment|loan installment
disbursement|document|the release of loan funds|loan payment
repayment|schedule|money paid back against a loan|loan installment
npl|snapshot|a non-performing loan|loan default
default|config|failure to meet a debt obligation|loan npl
rating|reference|a credit-quality grade|risk obligor
risk|reference|a measure of potential loss|rating exposure
"""
GLOSSARY += """
transaction|document|a posted money movement on an account|posting debit credit amount value
holder|entity|a customer holding an account|joint primary account customer
installment|schedule|a scheduled loan repayment|due loan schedule
schedule|schedule|planned repayment dates and amounts|installment due
statement|snapshot|a financial statement or account statement|ledger balance period
rate|reference|an interest or exchange rate|interest exchange fx
exchange|reference|currency exchange|rate fx currency
officer|entity|a bank employee responsible for clients|relationship manager staff
"""
ABBREVIATIONS = """
cif|customer
dda|deposit account
gl|general ledger
drcr|debit credit
dr|debit
cr|credit
fx|exchange rate
xrat|exchange rate
eod|end of day
td|term deposit
rm|relationship manager
"""
GLOSSARY += """
plastic|entity|a physical card issued (embossed) for a card account|card emboss pan expiry
emboss|log|printing of card details onto a plastic|plastic card
cardholder|entity|the person a card is issued to|customer card holder
pan|reference|primary account number of a card|card plastic
bin|reference|bank identification number, the first digits of a card number|card issuer network
merchant|entity|a business that accepts card payments|acquirer mcc store terminal
acquirer|entity|the bank that processes card payments for merchants|merchant terminal
issuer|entity|the bank that issues cards|card bin
mcc|reference|merchant category code classifying merchants|merchant category
authorization|log|an approval request for a card payment|authorisation approval card merchant response
authorisation|log|an approval request for a card payment|authorization approval card merchant
approval|log|a granted request|authorization
clearing|document|the presentment and posting of authorised card transactions|cleared settlement presentment posting
presentment|document|submission of a card transaction for settlement|clearing settlement
chargeback|document|a disputed card transaction returned to the merchant|dispute reason case
dispute|document|a contested transaction or charge|chargeback case reason
statement|document|a periodic summary of a card or deposit account|account cycle balance
limit|reference|a credit or spending limit|credit account
nostro|entity|an account held at another bank in its currency|correspondent account
vostro|entity|an account another bank holds with us|correspondent account
correspondent|entity|a bank providing services to another bank|nostro vostro
swift|reference|interbank messaging network or bank identifier|bic message
bic|reference|bank identifier code|swift bank
iban|reference|international bank account number|account
standing|schedule|a recurring payment instruction|order payment
mandate|document|an authorisation to debit an account|direct debit
remittance|document|a transfer of money to a beneficiary|transfer beneficiary payment
beneficiary|entity|the recipient of a payment|payee remittance
payee|entity|the receiver of a payment|beneficiary
kyc|document|know-your-customer verification|customer due diligence review
aml|log|anti-money-laundering monitoring|alert sanction screening
screening|log|checking parties against lists|sanction aml
sanction|reference|a restriction list entry|screening aml
collateral|entity|an asset pledged to secure a loan|loan security
guarantee|document|a promise to pay another's debt|collateral loan
delinquency|log|an overdue state of a credit account|arrears overdue
arrears|log|overdue amounts|delinquency overdue
"""
ABBREVIATIONS += """
hd|holder; header
hldr|holder
auth|authorization
clr|clearing
cbk|chargeback
dspt|dispute
mrch|merchant
acq|acquirer
plstc|plastic
crdhldr|cardholder
stmt|statement
emb|emboss
"""
GLOSSARY += """
lc|document|a letter of credit issued for trade|credit applicant beneficiary amendment presentation
letter|document|a letter of credit|credit trade
amendment|document|a change to a letter of credit or guarantee|lc change
presentation|document|documents presented under a letter of credit|documents discrepancy drawing
discrepancy|log|a document defect found on presentation|presentation reason
applicant|entity|the party requesting a letter of credit|lc customer
drawing|document|a payment request under a letter of credit|presentation settlement
"""
ABBREVIATIONS += """
bg|bank guarantee
lc|letter of credit
discr|discrepancy
pres|presentation
amnd|amendment
relmgr|relationship manager
"""
