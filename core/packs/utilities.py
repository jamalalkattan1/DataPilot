KEY, TITLE, STATUS = "utilities", "Utilities (electricity, gas, water) vocabulary pack", "vocabulary-only"
GLOSSARY = """
meter|entity|a device measuring consumption|reading register installation exchange serial
reading|log|a recorded meter value|meter consumption
consumption|log|energy or water used|reading interval usage
interval|log|consumption recorded per short period|load profile reading
feeder|entity|a distribution circuit supplied from a substation|substation circuit outage
substation|entity|a facility transforming voltage|feeder grid
circuit|entity|an electrical distribution line|feeder
premise|entity|a property where supply is delivered|service point address
premises|entity|a property where supply is delivered|service point address
outage|log|an interruption of supply|cause feeder incident restoration
restoration|log|return of supply after an outage|outage
tariff|reference|a price structure for supply|rate plan
supply|document|delivery of a utility to a premise|service point contract
contract|document|an agreement to supply|account customer
occupancy|link|which customer occupies a premise over time|move tenant account
tenant|entity|a customer renting a premise|occupancy
connection|document|a physical connection to the network|service point premise
installation|entity|equipment installed at a premise|meter premise
grid|reference|the distribution network|feeder substation
"""
ABBREVIATIONS = """
mtr|meter
rdg|reading
sp|service point; supply point
prem|premise
ami|advanced metering
kwh|kilowatt hour
wo|work order
xchg|exchange
ca|contract account
"""
GLOSSARY += """
hydrant|entity|a water outlet for fire fighting|asset valve main
valve|entity|a device controlling water flow|asset main
main|entity|a water pipe|asset valve break
shutoff|log|an interruption of water supply|outage main break
order|document|a service order for field work|work crew dispatch
dispatch|log|assignment of a crew to a job|crew order assignment
ratepayer|entity|a customer billed for utility service|account customer
"""
ABBREVIATIONS += """
so|service order
svc|service
fld|field
matl|material
"""
