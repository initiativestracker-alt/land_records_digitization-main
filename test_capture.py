"""Run: .venv/bin/python test_capture.py. No external services needed."""
import json, os, tempfile, uuid
from unittest.mock import Mock, patch
from pathlib import Path
from fastapi.testclient import TestClient
from folio_capture.api import create_app
from folio_capture.store import Store
from folio_capture.export import csv_bytes
from folio_capture.checks import validate_entry
from folio_capture.annotations import locate
from test_pdf_to_folio import check


def check_orientation():
    from folio_capture.vision import orient_box
    page = {'tesseract': {'words': [
        {'text': 'TRANSFER', 'box': [180, 490, 300, 512]},
        {'text': 'OF', 'box': [308, 490, 340, 512]},
        {'text': 'PART', 'box': [348, 490, 420, 512]}]}}
    # The model returned [top,left,bottom,right]; OCR reading order confirms the horizontal box.
    assert orient_box([490, 180, 512, 420], page, ['TRANSFER OF PART']) == [180.0, 490.0, 420.0, 512.0]
    # A correctly oriented box is never rotated.
    assert orient_box([180, 490, 420, 512], page, ['TRANSFER OF PART']) == [180.0, 490.0, 420.0, 512.0]
    # Without matching OCR text there is no evidence, so the box is untouched.
    assert orient_box([490, 180, 512, 420], page, ['UNRELATED']) == [490.0, 180.0, 512.0, 420.0]
    # Replacing an already-swapped box is a no-op, so a re-run is idempotent.
    once = orient_box([490, 180, 512, 420], page, ['TRANSFER OF PART'])
    assert orient_box(once, page, ['TRANSFER OF PART']) == once
    # A box whose swap would be degenerate is returned unchanged.
    assert orient_box([0, 0, 1000, 1000], page, ['TRANSFER OF PART']) == [0.0, 0.0, 1000.0, 1000.0]
    sample = Path('extracted.json')
    if sample.exists():
        folio = json.loads(sample.read_text(encoding='utf-8'))
        pages = folio['pages']
        entry = folio['entries'][2]
        assert orient_box(entry['regions'][0]['box'], pages[0], [entry['label'], entry['new_folio_hint']]) == [154.0, 478.0, 970.0, 608.0]
        assert orient_box(folio['metadata_sources'][0]['box'], pages[0], list(folio['metadata'].values())) == [160.0, 85.0, 850.0, 222.0]
        evidence = entry['field_evidence']['FT_FOLIO_TEXT[0].FT_ENTRY_TEXT_TYPE_NAME']
        transfer = evidence['sources'][0]
        assert orient_box(transfer['box'], pages[0], [transfer['quote'], evidence['value'] or '']) == [175.0, 486.0, 344.0, 501.0]


def check_model_call_audit():
    from pydantic import BaseModel
    from folio_capture.engine import model_json

    os.environ.setdefault("GEMINI_API_KEY", "test-key")

    class Reply(BaseModel):
        ok: bool

    response = Mock()
    response.text = '{"ok":true}'
    response.usage_metadata = Mock(prompt_token_count=3, candidates_token_count=2)
    client = Mock()
    client.models.generate_content.side_effect = [TimeoutError(), response, response]
    events = []
    context = {"lineage_id": "lineage-1", "attempt": 2, "operation": "entry_extraction",
               "phase": "entry_capture", "entry_id": "entry-7", "entry_type": "Lease",
               "page_numbers": [1, 2]}
    audit = lambda event_type, details, created: events.append(
        {"type": event_type, "details": details, "time": created})
    with patch("folio_capture.engine.genai.Client", return_value=client), \
            patch("folio_capture.engine.time.sleep"):
        result, usage = model_json("private prompt", [], Reply, audit, context)
        context["phase"] = "schema_validation_retry"
        model_json("private retry prompt", [], Reply, audit, context)

    assert result == {"ok": True} and len(usage) == 1
    assert [event["type"] for event in events] == [
        "model_call_started", "model_call_failed", "model_call_started",
        "model_call_completed", "model_call_started", "model_call_completed"]
    first, retry, followup = events[0], events[2], events[4]
    assert first["details"]["lineage_id"] == retry["details"]["lineage_id"] == "lineage-1"
    assert first["details"]["call_group_id"] == retry["details"]["call_group_id"]
    assert first["details"]["call_id"] != retry["details"]["call_id"]
    assert retry["details"]["request_attempt"] == 2
    assert followup["details"]["parent_call_group_id"] == first["details"]["call_group_id"]
    assert first["details"]["entry_id"] == "entry-7"
    assert events[1]["details"]["will_retry"] is True
    assert events[3]["details"]["duration_ms"] >= 0
    assert events[3]["details"]["input_tokens"] == 3


def check_source_deletion():
    os.environ.update(APP_USERNAME='test', APP_PASSWORD='test-password-long-enough')
    with tempfile.TemporaryDirectory() as root:
        store = Store(Path(root) / 'state.db')
        for source_id in ('one', 'two'):
            store.call('put_source', source={
                'id': source_id, 'filename': f'{source_id}.pdf', 'hash': source_id, 'page_count': 1})
        shared = store.call('create_batch', source_ids=['one', 'two'], actor='test')
        cleanup_results, deleted_batches = [], []
        client = TestClient(create_app(
            store.call, lambda *args: 'worker', lambda *args: None, lambda *args: 'task',
            lambda *args: None, lambda path: b'',
            delete_batch=lambda batch_id, batch: deleted_batches.append((batch_id, batch)),
            delete_source=lambda result: cleanup_results.append(result) or []))
        client.auth = ('test', 'test-password-long-enough')
        assert client.delete('/api/sources/one').status_code == 409

        store.call('update_batch', id=shared['id'], changes={'status': 'complete'})
        for source_id in ('one', 'two'):
            store.call('put_folio', attempt=shared['attempt'], folio={
                'batch_id': shared['id'], 'source_id': source_id, 'revision': 1, 'entries': []})
        single = store.call('create_batch', source_ids=['one'], actor='test')
        store.call('update_batch', id=single['id'], changes={'status': 'complete'})
        store.call('put_folio', attempt=single['attempt'], folio={
            'batch_id': single['id'], 'source_id': 'one', 'revision': 1, 'entries': []})

        response = client.delete('/api/sources/one')
        assert response.status_code == 200, response.text
        assert response.json()['deleted_batches'] == 1
        assert response.json()['updated_batches'] == 1
        assert len(cleanup_results) == 1
        assert [source['id'] for source in store.call('sources')] == ['two']
        assert [batch['id'] for batch in store.call('batches')] == [shared['id']]
        retained = store.call('batch', id=shared['id'])
        assert retained['source_ids'] == ['two']
        assert [folio['source_id'] for folio in store.call(
            'folios', batch_id=shared['id'], version='current')] == ['two']
        assert client.get('/api/sources/one/history').status_code == 404

        response = client.delete(f"/api/batches/{shared['id']}")
        assert response.status_code == 200, response.text
        assert deleted_batches[0][0] == shared['id']
        assert any(event['type'] == 'batch_deleted'
                   for event in store.call('source_history', id='two')['events'])


def main():
    check()
    check_orientation()
    check_model_call_audit()
    check_source_deletion()
    wrong_box = {'box': [170, 475, 182, 520], 'quote': '1978'}
    page_ocr = {'tesseract': {'words': [{'text': '1978', 'box': [280, 250, 330, 265]}]}}
    assert locate(wrong_box, '1978', page_ocr) == [
        {'box': [280, 250, 330, 265], 'locator': 'ocr'}]
    duplicate_ocr = {'tesseract': {'words': [
        {'text': '1978', 'box': [280, 250, 330, 265]},
        {'text': '1978', 'box': [400, 750, 450, 765]}]}}
    assert locate(wrong_box, '1978', duplicate_ocr) == [
        {'box': [170.0, 475.0, 182.0, 520.0], 'locator': 'model'}]
    os.environ.update(APP_USERNAME='test', APP_PASSWORD='test-password-long-enough')
    with tempfile.TemporaryDirectory() as root:
        store=Store(Path(root)/'state.db')
        store.call('put_source', source={'id':'parcel','filename':'parcel.pdf','hash':'abc','page_count':1})
        batch=store.call('create_batch',source_ids=['parcel'],actor='test')
        bid=batch['id']
        store.call('update_batch',id=bid,changes={'status':'running'},actor='worker')
        store.call('update_batch',id=bid,source_id='parcel',stage='Rendering and OCR')
        call_started=batch['created']
        store.call('record_history_event',source_id='parcel',batch_id=bid,
                   event_type='model_call_started',actor='worker',created=call_started,
                   details={'lineage_id':'lineage-test','call_id':'call-test'})
        entry={'id':'entry','entry_type':'Description of Land','status':'','regions':[{'page':1,'box':[0,0,1000,1000]}], 'attributes':{'FT_FOLIO_TEXT':[{'REG_ON_FIRST_REG':'N'}]},'field_evidence':{},'relationships':[],'reasons':[],'review_status':'needs_review'}
        folio={'batch_id':bid,'source_id':'parcel','source_filename':'parcel.pdf','revision':1,'metadata':{'folio_number':'123'},'pages':[{}],'entries':[entry],'issues':[],'directory':root}
        store.call('put_folio', folio=folio, attempt=1)
        extracted=csv_bytes(folio)
        client=TestClient(create_app(store.call,lambda *a:'worker',lambda *a:None,lambda *a:'task',lambda *a:None,lambda p:b'PK-test' if p.endswith('.zip') else extracted))
        for path in ['/', '/assets/anything.js','/api/schema',f'/api/batches/{bid}/download',f'/api/batches/{bid}/folios/parcel/pages/1','/api/sources/parcel/history']:
            assert client.get(path).status_code==401, path
        client.auth=('test','test-password-long-enough')
        assert client.get('/').status_code==200
        assert client.get(f'/api/batches/{bid}/download').status_code==409
        assert client.post('/api/batches',json={'source_ids':['parcel']},headers={'Origin':'https://evil.example'}).status_code==403
        store.call('update_batch',id=bid,changes={'downloads_ready':True,'status':'complete'})
        url=f'/api/batches/{bid}/folios/parcel'
        original=client.get(url+'/csv').content
        action={'revision':1,'action_id':uuid.uuid4().hex,'action':{'kind':'metadata','values':{'folio_number':'456'}}}
        assert client.post(url+'/review',json=action).status_code==200
        assert client.post(url+'/review',json=action).json()['revision']==2
        action['action_id']=uuid.uuid4().hex
        assert client.post(url+'/review',json=action).status_code==409
        assert client.get(url+'/csv').content==original
        assert client.get(url+'/csv?version=current').content!=original
        assert client.get(url+'/csv?version=reviewed').status_code==409
        assert client.post(url+'/review',json={'revision':2,'action_id':uuid.uuid4().hex,'action':{'kind':'add','entry_type':'Other','regions':[{'page':1,'box':[10,10,100,100]}]}}).status_code==200
        assert len(store.call('audit',batch_id=bid,source_id='parcel')[0]['before']['entries'])==1
        history=client.get('/api/sources/parcel/history')
        assert history.status_code==200
        events=history.json()['events']
        event_types=[event['type'] for event in events]
        assert event_types[0]=='source_uploaded'
        assert {'batch_queued','batch_status','processing_stage','folio_extraction_completed','review_action'} <= set(event_types)
        call_event=next(event for event in events if event['type']=='model_call_started')
        assert call_event['time']==call_started and call_event['details']['lineage_id']=='lineage-test'
        identity_change=next(event for event in events if event['type']=='review_action' and event['details']['kind']=='metadata')
        assert identity_change['details']['changes']==[{'field':'folio_number','before':'123','after':'456'}]
        cancelled=json.loads(json.dumps(entry));cancelled['status']='Y';validate_entry(cancelled,[{}]);assert not cancelled['attributes']
        lookup=json.loads(json.dumps(entry));lookup['attributes']['FT_EASEMENT_DOM_REG']=[{'FOLIO_ID':'123'}];validate_entry(lookup,[{}]);assert lookup['attributes']['FT_EASEMENT_DOM_REG'][0]['FOLIO_ID']==''
        assert client.get(f'/api/batches/{bid}/download').content[:2]==b'PK'
        manual = client.get(f'/api/batches/{bid}/download?version=current&format=manual')
        assert manual.status_code == 200 and 'spreadsheetml.sheet' in manual.headers['content-type']
        assert client.get(f'/api/batches/{bid}/download?version=reviewed&format=manual').status_code == 409
        assert client.delete(f'/api/batches/{bid}').status_code==200
        retained=client.get('/api/sources/parcel/history').json()['events']
        assert any(event['type']=='batch_deleted' for event in retained)
        assert sum(event['type']=='review_action' for event in retained)==2
        import cv2, numpy as np
        from folio_capture.vision import deletion_geometry
        image=np.full((200,400,3),255,dtype=np.uint8)
        cv2.line(image,(20,65),(380,65),(0,0,255),3)
        path=Path(root)/'deletion.png';cv2.imwrite(str(path),image)
        words=[{'box':[50,200,400,450]},{'box':[450,200,900,450]}]
        assert deletion_geometry(path,[{'page':1,'box':[0,0,1000,1000]}],words)
        assert not deletion_geometry(path,[{'page':1,'box':[0,500,1000,1000]}],words)
        from folio_capture.engine import process_folio
        page_dir=Path(root)/'source';page_dir.mkdir();(page_dir/'page-0001.pdf').write_bytes(b'test fixture')
        source={'id':'fixture','filename':'fixture.pdf','hash':'fixture','pages_path':str(page_dir)}
        inventory={'metadata':{'folio_number':'123','county':'Antrim'},'metadata_sources':[],'metadata_evidence':{},
            'entries':[{'key':str(i),'parent_key':('self' if i==0 else 'shared' if i<3 else ''),'entry_type':'Description of Land','status':'',
                        'label':'','new_folio_hint':'','regions':[{'page':1,'box':[0,0,1000,1000]}]} for i in range(6)],
            'excluded_regions':[],'notes':[]}
        def extract(e,f,d):
            e['attributes']={'FT_FOLIO_TEXT':[{'REG_ON_FIRST_REG':'N'}]}
            return e,[]
        def extract_batch(entries,f,d):
            return [(extract(e,f,d)[0],[]) for e in entries]
        def render(pdf,destination): cv2.imwrite(str(destination),np.full((200,200,3),255,np.uint8))
        with patch('folio_capture.engine.render_page',side_effect=render), patch('folio_capture.engine.tesseract_page',return_value={'words':[],'blank':False}), patch('folio_capture.engine.model_json',return_value=(inventory,[])), patch('folio_capture.engine.extract_entry',side_effect=extract), patch('folio_capture.engine.extract_batch',side_effect=extract_batch), patch('folio_capture.engine.entry_signals',return_value={'deletion_strokes':[{'page':1,'colour':'dark'}]}):
            first=process_folio(source,'test',Path(root)/'attempt-1',lambda images:[{'words':[]}])
        assert all(e['status']=='' and e['attributes'] for e in first['entries']), 'An underline must not suppress the whole entry'
        assert all('CHECK_CANCELLATION_SCOPE' in e['reasons'] for e in first['entries'])
        assert [e['parent_id'] for e in first['entries']]==['','shared','shared','','',''], 'Only actual shared source entries are split'
        def unexpected(*args): raise AssertionError('Resume repeated completed work')
        with patch('folio_capture.engine.render_page',side_effect=unexpected), patch('folio_capture.engine.model_json',side_effect=unexpected), patch('folio_capture.engine.extract_entry',side_effect=unexpected):
            resumed=process_folio(source,'test',Path(root)/'attempt-3',unexpected)
        assert [e['id'] for e in first['entries']]==[e['id'] for e in resumed['entries']]
    print('Capture checks passed: authentication, snapshots, revisions, review gates, suppression and lookups')

if __name__=='__main__': main()
