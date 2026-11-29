KEY, TITLE, STATUS = "manufacturing", "Manufacturing vocabulary pack", "vocabulary-only"
GLOSSARY = """
bom|link|bill of materials, the components needed to make a product|material assembly component
component|entity|a part used in an assembly|material bom
assembly|entity|a product made from components|bom material
work|document|production work|order operation
workorder|document|an instruction to produce a quantity of a product|production job
operation|log|a step in a production routing|work order routing
routing|schedule|the sequence of production steps|operation workcentre
workcentre|reference|a machine or area where work is done|machine resource
machine|reference|production equipment|workcentre
scrap|log|material wasted in production|yield quality
yield|snapshot|good output as a share of input|scrap quality
inspection|log|a quality check|qc defect quality
qc|log|quality control|inspection defect
defect|log|a failure to meet quality requirements|inspection qc
lot|entity|a batch of produced material|batch traceability
batch|entity|a quantity produced together|lot
shift|schedule|a working period|workcentre
maintenance|log|upkeep of equipment|machine
"""
GLOSSARY += """
routing|reference|the sequence of operations to make a product|operation work center
operation|log|one step of a production routing|routing work center
batch|document|a quantity produced together|lot production
lot|document|a traceable quantity of material|batch
scrap|log|material discarded in production|quality yield
yield|snapshot|good output as a share of input|scrap production
downtime|log|time a machine is not producing|machine maintenance
shift|schedule|a working period of a crew|crew roster
"""
GLOSSARY += """
plant|entity|a factory site|site facility line
nonconformance|document|a recorded quality defect against a specification|defect quality ncr
ncr|document|non-conformance report of a quality defect|defect quality
defect|log|a quality fault|nonconformance inspection
inspection|document|a quality check|result defect
downtime|log|a period when equipment is stopped|equipment stoppage reason
equipment|entity|a machine|asset downtime maintenance
"""
ABBREVIATIONS = """
plnt|plant
rtg|routing
ops|operation
eqpt|equipment
"""
