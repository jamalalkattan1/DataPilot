KEY, TITLE, STATUS = "retail", "Retail vocabulary pack", "vocabulary-only"
GLOSSARY = """
shopper|entity|a customer who shops|customer loyalty member
loyalty|config|a rewards programme|shopper member tier
basket|document|the set of items bought in one sale|receipt sale order
sku|entity|a stock keeping unit, a sellable product variant|product item
promotion|reference|a time-limited offer|discount campaign
promo|reference|a promotion|promotion discount
discount|reference|a reduction in price|promotion
coupon|reference|a voucher giving a discount|promotion
pos|reference|point of sale|store terminal
tier|reference|a level in a programme|loyalty
planogram|config|shelf layout|store
markdown|document|a price reduction|price discount
"""
GLOSSARY += """
cart|document|items selected for purchase online|basket order checkout
checkout|log|completion of an online purchase|cart order payment
seller|entity|a merchant selling on a marketplace|marketplace vendor listing
listing|entity|a product offered by a seller|seller product sku
marketplace|reference|a platform where sellers offer products|seller listing
wishlist|link|products a customer saved for later|customer product
review|document|a customer rating of a product|rating product customer
rating|log|a score given by a customer|review
fulfilment|document|picking, packing and shipping an order|order shipment warehouse
fulfillment|document|picking, packing and shipping an order|order shipment warehouse
rma|document|return merchandise authorisation|return refund
voucher|document|a code worth money or a discount|coupon gift
giftcard|document|stored-value card|voucher payment
"""
