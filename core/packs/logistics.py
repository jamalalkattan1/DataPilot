KEY, TITLE, STATUS = "logistics", "Logistics vocabulary pack", "vocabulary-only"
GLOSSARY = """
shipment|document|goods sent from origin to destination|consignment freight delivery origin destination weight booking recipient service
consignment|document|a batch of goods shipped together|shipment freight
freight|document|goods carried by transport and the charge for it|shipment consignment
cargo|document|goods carried|shipment freight
carrier|entity|a transport company|courier haulier
courier|entity|a delivery company|carrier
driver|entity|a person driving a vehicle|vehicle trip employee
vehicle|entity|a truck or van used for transport|fleet driver trip
truck|entity|a goods vehicle|vehicle
fleet|entity|a group of vehicles|vehicle
trip|document|a journey made by a vehicle|route leg driver
route|reference|a planned path between locations|trip leg driver vehicle run stop origin
leg|link|one segment of a trip|trip route consignment
depot|reference|a storage and dispatch facility|warehouse hub
warehouse|reference|a storage facility for goods|depot stock
hub|reference|a transfer point in a network|depot
dispatch|log|the sending out of goods|shipment
fuel|log|fuel purchased or consumed by vehicles|vehicle expense
delivery|log|arrival of goods at the destination|shipment
pod|log|proof of delivery|delivery
"""
GLOSSARY += """
waybill|document|a document accompanying a shipment|shipment consignment awb
customer|entity|a party sending or paying for shipments|shipper account
customs|document|border clearance of goods|declaration duty clearance value
declaration|document|a statement of goods for customs|customs value clearance
attempt|log|one delivery try|outcome delivery driver route
tracking|log|scan events following a shipment|scan checkpoint
checkpoint|log|a recorded stage of a shipment journey|tracking scan
sorting|reference|a hub where parcels are sorted|hub center
piece|document|a single package of a shipment|parcel weight
parcel|document|a package|piece shipment
manifest|document|a list of goods carried|shipment
location|reference|a storage bin or place|warehouse zone
capacity|snapshot|maximum load or volume|vehicle warehouse
payload|snapshot|maximum carried weight|vehicle
"""
ABBREVIATIONS = """
awb|air waybill
pod|proof of delivery
bol|bill of lading
eta|estimated arrival
sla|service level
hs|tariff code
"""
GLOSSARY += """
hub|entity|a central facility where shipments are sorted and transferred|facility depot gateway station sort
gateway|entity|a facility where shipments enter or leave a network|hub port customs
depot|entity|a local operating facility|hub warehouse
manifest|document|a list of shipments carried on a movement|shipment load flight
customs|document|clearance of goods across a border|declaration duty broker tariff
declaration|document|a customs declaration for goods|customs duty hs
duty|document|a tax levied on imported goods|customs tariff declaration
hs|reference|harmonized system commodity code|commodity customs tariff
commodity|reference|a type of goods|hs product
broker|entity|an agent clearing goods or arranging transport|customs agent
consignee|entity|the receiver of a shipment|recipient consignor
consignor|entity|the sender of a shipment|shipper consignee
shipper|entity|the party sending a shipment|consignor sender customer
awb|reference|air waybill number|waybill shipment
waybill|document|a document accompanying a shipment|shipment awb
scan|log|a tracking scan of a parcel|tracking event parcel
parcel|entity|a package in transit|shipment piece scan
piece|entity|one physical item of a shipment|parcel
attempt|log|a delivery attempt|delivery driver
pod|document|proof of delivery|delivery signature
incoterm|reference|delivery terms between buyer and seller|trade
"""
ABBREVIATIONS += """
shp|shipment
wbl|waybill
pcl|parcel
cstm|customs
decl|declaration
attmpt|attempt
dlv|delivery
"""
