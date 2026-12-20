"""Frontend-only native card verification. Every request is fulfilled or denied."""
import json
from pathlib import Path
from urllib.parse import urlparse

import os

import pytest
from playwright.sync_api import expect, sync_playwright

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_MAILBOX_BROWSER_TESTS") != "1", reason="isolated browser opt-in"
)

ROOT = Path(__file__).resolve().parents[1]
SHOTS = ROOT / '.agents/plans/shared-mailboxes/receipts/native-signals-ui'


def test_native_signals_company_research_and_home_runtime():
    records = [dict(id=str(i), company_id=str(i), payload=dict(name=f'Example Company {i:02}', domain=f'company-{i}.example', relationship={'type':'prospect'}, funding_events=[dict(announcement_date='2026-10-01', source_url='https://source.example/news')]), status='queued', priority_admitted=True, fit_status='fund_alert_priority', concept=None, current_relationship_hold=None) for i in range(50)]
    records[45].update(status='concept_pending_review', senior_person={'name':'Jane Example','title':'Chief People Officer'}, concept={'subject':'Employee journeys','body':'Hi Jane,\nIs employee onboarding a priority?\nAlex'})
    records[46]['payload']['name'] = '<img src=x onerror=alert(1)>'
    records[46]['payload']['funding_events'][0]['source_url'] = 'javascript:alert(1)'
    runtime = dict(desired_on=True,status='running',task_running=True,phase='source research',company='Example Company 01',processed=2,total=10,last_active_at='2026-10-30T13:00:00Z',sending_paused=True,mode='research_only',budget=dict(context_used=53,context_daily_limit=100,concepts_today=8,concept_daily_limit=10))
    event = dict(event_type='HR_LEADERSHIP_CHANGE',event_subject='Jane Example',person_title='Chief People Officer',strength='strong',quote='Jane Example was appointed Chief People Officer.',publication_date='2026-10-01',source_urls=['https://source.example/hr'])
    hr = dict(leads=[dict(company='Example Company 45',company_id='45',status='company_fit_review',rank_reason='Senior HR leadership change',events=[event],preview={'subject':'People priorities','body':'Which employee priorities are you reviewing?'})],context_used=169,context_limit=5000,verifier_calls=13,verifier_limit=50,running=False)
    catalog = dict(summary={'confirmed':1},groups=[dict(label='Discovery — who exists',blurb='How Harvey finds businesses.',signals=[dict(code='FOUND_IN_SERP',label='Discovered via search',description='The business appeared in a target-market search.',status='confirmed',cost_note='included in the search above')])])
    companies=[dict(id=str(i),name=r['payload']['name'],domain=r['payload']['domain'],source='fund_alert') for i,r in enumerate(records)]
    writes=[]
    def route(request):
        path=urlparse(request.request.url).path
        if not request.request.url.startswith('https://harvey.test/'):
            request.abort();return
        if path.startswith('/api/'):
            if request.request.method=='POST':
                writes.append((path,request.request.post_data_json))
                if path.endswith('/stop'):runtime.update(desired_on=False,status='stopped')
                elif path.endswith('/start'):runtime.update(desired_on=True,status='waiting_budget',sending_paused=False)
                elif path.endswith('/review'):records[int(path.split('/')[-2])]['user_reviewed']=True
                else:raise AssertionError(path)
                payload={'success':True}
            else:
                payload={'/api/signals':catalog,'/api/companies':companies,'/api/funding-research':dict(records=records,total=50,priority_source_count=50),'/api/hr-research':hr,'/api/research-runtime':runtime}.get(path,[] if path.endswith('/contacts') else {})
            request.fulfill(content_type='application/json',body=json.dumps(payload));return
        local=ROOT/'harvey/web'/('index.html' if path=='/' else path.removeprefix('/static/'))
        if local.is_file():request.fulfill(path=str(local))
        else:request.abort()
    with sync_playwright() as p:
        b=p.chromium.launch();page=b.new_page(viewport={'width':1440,'height':1100},color_scheme='dark');page.route('**/*',route)
        page.goto('https://harvey.test/')
        SHOTS.mkdir(parents=True,exist_ok=True)
        def shots(name):
            for width in (1440,390):
                page.set_viewport_size({'width':width,'height':1100});page.evaluate('scrollTo(0,0)')
                assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
                page.screenshot(path=str(SHOTS/f'{name}-{width}.png'),full_page=True)
            page.set_viewport_size({'width':1440,'height':1100})
        page.locator("nav").get_by_role("button",name="Signals",exact=True).click()
        expect(page.locator('#signals-groups')).to_contain_text('Discovered via search')
        signals=page.locator('#signals')
        assert signals.locator('.research-row').count()==0
        assert signals.locator('#research-runtime').count()==0
        assert 'Example Company' not in signals.inner_text()
        assert 'Jane Example' not in signals.inner_text()
        assert signals.get_by_role('button',name='Turn off',exact=True).count()==1
        shots('signals-definitions')
        page.locator("nav").get_by_role("button",name="Today",exact=True).click()
        expect(page.locator('#research-runtime')).to_contain_text('Research running')
        expect(page.locator('#research-runtime')).to_contain_text('Sending paused')
        shots('home-research')
        page.get_by_role('button',name='Stop research',exact=True).click()
        expect(page.locator('#research-runtime')).to_contain_text('Research stopped')
        page.get_by_role('button',name='Start research',exact=True).click()
        expect(page.locator('#research-runtime')).to_contain_text('Research waiting · daily limit')
        expect(page.locator('#research-runtime')).to_contain_text('Sending active')
        expect(page.locator('#research-runtime')).not_to_contain_text('Sending status unavailable')
        page.locator("nav").get_by_role("button",name="Companies",exact=True).click()
        expect(page.locator('#companies-list tbody tr')).to_have_count(50)
        page.locator('#companies-list tbody tr').nth(45).click()
        fund=page.locator('#company-funding-research');hr_el=page.locator('#hr-company-evidence')
        expect(fund).to_contain_text('Jane Example · Chief People Officer')
        expect(hr_el).to_contain_text('HR leadership change')
        assert fund.locator('section').count()==1
        assert 'Example Company 01' not in page.locator('#companies-list').inner_text()
        for clutter in ('Buying need','budget remain','company_fit_review','strong','held observations','not send-ready'):
            assert clutter not in page.locator('#companies-list').inner_text()
        assert fund.get_by_role('link',name='Read source').first.get_attribute('href')=='https://source.example/news'
        concept=fund.locator('.research-concept summary');concept.focus();page.keyboard.press('Enter')
        expect(fund.locator('.research-concept .pre-wrap')).to_be_visible()
        assert 'Hi Jane,' in fund.inner_text()
        assert fund.locator('.research-concept .pre-wrap').evaluate('e=>getComputedStyle(e).whiteSpace')=='pre-wrap'
        assert fund.locator('.research-audit').is_visible() is False
        shots('company-research')
        # Facts and original audit remain accessible without creating contacts/outbox.
        fund.locator('summary',has_text='Research history').first.click()
        fund.locator('summary',has_text='Source evidence and research history').click()
        expect(fund.locator('.research-audit')).to_contain_text('fund_alert_priority')
        fund.get_by_role('button',name='Mark research reviewed',exact=True).click()
        fund.locator('summary',has_text='Research history').first.click()
        expect(fund.get_by_role('button',name='Research reviewed',exact=True)).to_be_disabled()
        # No cross-company leakage; unsafe source data remains text.
        page.evaluate('showCompanyContacts(46)')
        expect(page.locator('#companies-list h3').first).to_contain_text('<img src=x onerror=alert(1)>')
        assert page.locator('#companies-list img').count()==0
        assert page.locator('#companies-list a[href^="javascript:"]').count()==0
        assert 'Jane Example' not in page.locator('#companies-list').inner_text()
        assert writes==[('/api/research-runtime/stop',{'confirm_stop':True}),('/api/research-runtime/start',{'confirm_research_only':True}),('/api/funding-research/45/review',{'confirm_review':True})]
        b.close()
