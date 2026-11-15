from gcoder.tools.write_file import Params
from pprint import pprint

schema = Params.model_json_schema()
pprint(schema)
