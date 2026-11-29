KEY, TITLE, STATUS = "hospitality", "Hospitality (hotels, resorts) vocabulary pack", "vocabulary-only"
GLOSSARY = """
hotel|entity|a property offering paid accommodation|property resort room
resort|entity|a hotel property offering leisure stays|hotel property
property|entity|a hotel or resort operated by the company|hotel resort
room|entity|a bookable unit of accommodation|hotel stay category rate
reservation|document|a booking of rooms for future dates|booking guest stay arrival departure
booking|document|a reservation|reservation guest
guest|entity|a person staying at the hotel|reservation profile folio
folio|document|a guest's bill of charges and payments during a stay|guest charge payment invoice
stay|document|a guest's period of residence|reservation guest room
housekeeping|log|cleaning and preparing rooms|room attendant task cleaning
attendant|entity|a staff member cleaning rooms|housekeeping staff
rate|reference|a nightly room price|room plan rack tariff
night|log|one night of a stay|rate stay
move|log|a change of room during a stay|room reassignment
agency|entity|a travel agency that books on behalf of guests|agent booking commission
"""
ABBREVIATIONS = """
rm|room
resv|reservation
rsv|reservation
gst|guest
hk|housekeeping
fol|folio
trav|travel
agnt|agent
"""
