"""Persist immutable schema revisions and validate wire producers/consumers.

Only schemas are stored here, never facts, grants or another workflow state tree.
Registration is explicit and transactional; replay cannot silently change a v1.
"""
import hashlib
import json
from src.workflow.contracts import CONTRACT_TYPES

def schema_bundle():
    for model in CONTRACT_TYPES:
        schema=model.model_json_schema()
        schema.update({'$schema':'https://json-schema.org/draft/2020-12/schema',
                       '$id':f'urn:gce-next:v1:{model.__name__}'})
        text=json.dumps(schema,sort_keys=True,separators=(',',':'))
        yield model.__name__,'gce-next/v1',hashlib.sha256(text.encode()).hexdigest(),text

def register_contracts(connection):
    """Caller owns transaction. Conflicts abort instead of redefining a revision."""
    inserted=0
    for name,version,digest,text in schema_bundle():
        previous=connection.execute('SELECT schema_digest FROM shared_contract_revisions WHERE contract_name=? AND schema_version=?',(name,version)).fetchone()
        if previous:
            if previous[0]!=digest:raise ValueError(f'Immutable contract revision changed: {name}/{version}')
            continue
        connection.execute('INSERT INTO shared_contract_revisions VALUES (?,?,?,?)',(name,version,digest,text));inserted+=1
    return inserted

def validate_wire(contract_name,payload):
    import jsonschema
    model=next((model for model in CONTRACT_TYPES if model.__name__==contract_name),None)
    if model is None:raise ValueError('Unknown contract')
    jsonschema.Draft202012Validator(model.model_json_schema()).validate(payload)
    return model.model_validate(payload)
