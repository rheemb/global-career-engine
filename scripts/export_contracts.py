"""Export canonical Pydantic contracts to language-neutral JSON Schema."""
import hashlib
import json
from pathlib import Path
from src.workflow.contracts import CONTRACT_TYPES

ROOT=Path(__file__).resolve().parents[1]
def main():
    directory=ROOT/'shared/schemas'; directory.mkdir(parents=True,exist_ok=True)
    manifest=[]
    for model in CONTRACT_TYPES:
        schema=model.model_json_schema()
        schema.update({'$schema':'https://json-schema.org/draft/2020-12/schema',
                       '$id':f'urn:gce-next:v1:{model.__name__}'})
        data=(json.dumps(schema,indent=2,sort_keys=True)+'\n').encode()
        path=directory/(model.__name__+'.v1.json'); path.write_bytes(data)
        manifest.append({'contract':model.__name__,'version':'gce-next/v1','sha256':hashlib.sha256(data).hexdigest()})
    (ROOT/'shared/contracts').mkdir(parents=True,exist_ok=True)
    (ROOT/'shared/contracts/manifest.json').write_text(json.dumps(manifest,indent=2)+'\n',encoding='utf8')
    print(f'Exported {len(manifest)} versioned schemas')
if __name__=='__main__': main()
