"""Export an AWS Context graph to portable forms (JSON, Taxi, OWL, Markdown).

AWS Context builds a map of a company's data, business terms and rules, but documents no export. This package reads
the map back out through Context's own read tools (search and traverse), adds what the sources themselves declare
(Glue columns and types, DynamoDB keys), and writes it somewhere you own.
"""

__version__ = "0.1.0"
SNAPSHOT_FORMAT = "aws-context-export/snapshot"
SNAPSHOT_VERSION = "1.0"
