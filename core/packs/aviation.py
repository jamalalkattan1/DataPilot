KEY, TITLE, STATUS = "aviation", "Airline operations vocabulary pack", "vocabulary-only"
GLOSSARY = """
aircraft|entity|an aeroplane operated by the airline|tail fleet registration airframe
fleet|reference|the set of aircraft of a type|aircraft type
flight|document|a scheduled air service|leg departure arrival station
leg|document|one take-off and landing of a flight|flight sector departure arrival
sector|document|one flight leg|leg flight
station|entity|an airport served by the airline|airport departure arrival
airport|entity|an aerodrome|station
crew|entity|pilots and cabin staff|assignment roster pairing captain
pairing|document|a sequence of flights assigned to crew|crew roster duty
roster|schedule|crew duty assignments|crew pairing
delay|log|late departure or arrival of a flight|code reason cause
passenger|entity|a person travelling on a flight|booking pnr ticket
pnr|document|passenger name record: an airline booking|booking reservation passenger itinerary
itinerary|document|the flights of a booking|pnr segment
segment|document|one flight within a booking|pnr itinerary
fuel|document|fuel loaded on an aircraft|uplift refuelling
uplift|document|fuel loaded onto an aircraft|fuel refuelling
maintenance|log|work on an aircraft|defect tech log
defect|log|a fault found on an aircraft|maintenance snag
"""
ABBREVIATIONS = """
acft|aircraft
flt|flight
stn|station
crw|crew
dly|delay; daily
mx|maintenance
upl|uplift
pax|passenger
"""
