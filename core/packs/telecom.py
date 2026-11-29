KEY, TITLE, STATUS = "telecom", "Telecom vocabulary pack", "vocabulary-only"
GLOSSARY = """
subscriber|entity|a customer holding a telecom service|line msisdn account
msisdn|reference|a mobile subscriber phone number|subscriber sim
sim|entity|a subscriber identity card|subscriber msisdn
cdr|log|call detail record of usage|usage call session
usage|log|consumption of a service|cdr call data
call|log|a voice connection|cdr usage
session|log|a data connection period|usage
recharge|document|prepaid credit added to a line|topup payment
topup|document|prepaid credit added to a line|recharge payment
tower|reference|a mobile network antenna site|cell site
cell|reference|a radio coverage area or antenna|tower site
tariff|reference|a service price plan|plan rate
roaming|log|use of a network abroad|usage
outage|log|loss of network service|incident fault
network|reference|the telecom infrastructure|tower cell
"""
GLOSSARY += """
account|entity|a billing account grouping subscriptions|billing customer invoice
plan|reference|a tariff plan or package of allowances|tariff package bundle allowance fee
package|reference|a bundle of allowances sold as a plan|plan tariff bundle allowance
bundle|reference|a combination of allowances|plan package
subscription|link|a subscriber's enrolment in a plan|plan subscriber
handset|entity|a mobile phone device|device imei model
device|entity|a terminal used on the network|handset imei model
site|reference|a radio site hosting antennas|tower cell bts
station|reference|a base station|site tower
sms|log|a text message event|message
message|log|a text message|sms
alarm|log|a network management alarm|severity site fault
incident|log|a service-affecting network incident|outage duration affected start site
outage|log|loss of network service|incident affected
ticket|document|a customer support case|complaint category
invoice|document|a periodic bill to an account|bill payment due
payment|document|money received against an invoice|invoice channel receipt
roaming|log|usage on a partner network abroad|visited partner tap
partner|entity|another operator|roaming
voice|log|voice call usage|call duration minute
"""
GLOSSARY = GLOSSARY.replace("subscriber|entity|a customer holding a telecom service|line msisdn account",
                            "subscriber|entity|a customer holding a telecom service|line msisdn account activation imsi sim")
ABBREVIATIONS = """
cdr|call detail record
msisdn|mobile number
imsi|subscriber identity
iccid|sim
imei|device
bts|base station
gprs|data usage
tap|roaming
ban|billing account
mrc|monthly recurring charge
plmn|network
nms|network management
arpu|average revenue per user
vplmn|visited network
"""
GLOSSARY += """
tap|document|transferred account procedure: roaming usage exchanged between operators|roaming partner record tadig
tadig|reference|code identifying a mobile operator for roaming|partner operator roaming
partner|entity|another operator with a roaming or interconnect agreement|roaming tadig interconnect
interconnect|document|traffic exchanged with another network|partner settlement
imsi|reference|international mobile subscriber identity on a sim|sim subscriber
imei|reference|identity of a mobile handset|handset device
apn|reference|access point name for data sessions|session data
porting|document|moving a number between operators|msisdn number
provisioning|log|activation of a service on the network|activation order service
activation|log|switching a service on|provisioning
allowance|reference|included minutes, messages or data in a plan|plan bundle
voucher|document|prepaid credit code|recharge topup
churn|log|a customer leaving the service|subscriber
dunning|log|collection steps for unpaid bills|invoice payment overdue
trouble|document|a reported service problem|ticket fault incident
"""
ABBREVIATIONS += """
sub|subscriber; subscription
trbl|trouble
tkt|ticket
rec|record
sess|session
ul|upload
dl|download
"""
