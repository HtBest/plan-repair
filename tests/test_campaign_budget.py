from concurrent.futures import ThreadPoolExecutor
import pytest

from formal_spec.experiments.campaign_budget import CampaignBudget
from formal_spec.experiments.gateway import Ledger


def test_campaign_survives_new_batches_and_crashes(tmp_path):
    path=tmp_path/'total.sqlite3'
    first=CampaignBudget(path,.01,'fixture')
    request=first.reserve(.006,tmp_path/'one')
    restarted=CampaignBudget(path,.01,'fixture')
    assert restarted.summary()['pending_requests']==1
    with pytest.raises(ValueError,match='exhausted'):restarted.reserve(.005,tmp_path/'two')
    first.reconcile(request,.002)
    missing=restarted.reserve(.007,tmp_path/'two')
    restarted.reconcile(missing,None)
    assert restarted.summary()['accounted_cost_usd']==pytest.approx(.009)
    with pytest.raises(ValueError,match='differs'):CampaignBudget(path,1000,'fixture')
    with pytest.raises(ValueError,match='differs'):CampaignBudget(path,.01,'other')


def test_concurrent_campaign_reservations_cannot_overdraw(tmp_path):
    path=tmp_path/'total.sqlite3'
    CampaignBudget(path,.01,'fixture')
    def reserve(i):
        try:return CampaignBudget(path,.01,'fixture').reserve(.002,tmp_path/str(i))
        except ValueError:return None
    with ThreadPoolExecutor(max_workers=8) as pool:ids=list(pool.map(reserve,range(12)))
    assert sum(x is not None for x in ids)==5
    assert CampaignBudget(path,.01,'fixture').summary()['remaining_budget_usd']==0


def test_ledgers_share_one_budget_and_reject_priority(tmp_path):
    campaign=CampaignBudget(tmp_path/'total.sqlite3',.003,'fixture')
    ledgers=[Ledger('frozen',10000,{'input':1,'output':2},.02,tmp_path/str(i),campaign=campaign) for i in range(2)]
    with pytest.raises(ValueError,match='standard'):ledgers[0].reserve({'model':'frozen','service_tier':'priority'})
    request=ledgers[0].reserve({'model':'frozen','max_tokens':100})
    ledgers[0].reconcile(request,{'usage':{'prompt_tokens':500,'completion_tokens':100}},200)
    request=ledgers[1].reserve({'model':'frozen','max_tokens':100})
    ledgers[1].reconcile(request,{},502)
    assert campaign.summary()['requests']==2
    assert campaign.summary()['accounted_cost_usd']>=sum(x.cost for x in ledgers)
    with pytest.raises(ValueError,match='campaign'):ledgers[0].reserve({'model':'frozen','max_tokens':1000})


def test_unlimited_campaign_records_but_never_refuses(tmp_path):
    path=tmp_path/'total.sqlite3'
    CampaignBudget(path,.01,'fixture').reserve(.01,tmp_path/'a')
    unlimited=CampaignBudget(path,'unlimited','fixture')
    for i in range(3):unlimited.reserve(5,tmp_path/str(i))
    summary=unlimited.summary()
    assert summary['budget_usd']=='unlimited' and summary['remaining_budget_usd'] is None
    assert summary['accounted_cost_usd']==pytest.approx(15.01) and summary['requests']==4
    with pytest.raises(ValueError,match='differs'):CampaignBudget(path,.01,'fixture')
