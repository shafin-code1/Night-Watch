import unicodedata
import pytest
from app.rules.evaluator import evaluate_condition, evaluate_rules


def leaf(fact='x', op='eq', value=1):
    return {'fact': fact, 'op': op, 'value': value}

@pytest.mark.parametrize('op,rhs,expected', [
    ('eq', 1, True), ('neq', 2, True), ('gt', 0, True), ('gte', 1, True),
    ('lt', 2, True), ('lte', 1, True), ('in', [0, 1], True),
    ('not_in', [2, 3], True),
])
def test_basic_operators(op, rhs, expected):
    assert evaluate_condition(leaf(op=op, value=rhs), {'x': 1}) is expected

@pytest.mark.parametrize('op', ['eq','neq','gt','gte','lt','lte','in','not_in','contains_any'])
def test_missing_null_and_incompatible_are_false_even_neq_not_in(op):
    rhs = ['a'] if op in ('in','not_in','contains_any') else 1
    assert evaluate_condition(leaf(op=op, value=rhs), {}) is False
    assert evaluate_condition(leaf(op=op, value=rhs), {'x': None}) is False


def test_is_missing_missing_and_null_only():
    c = {'fact':'x','op':'is_missing'}
    assert evaluate_condition(c,{})
    assert evaluate_condition(c,{'x':None})
    assert not evaluate_condition(c,{'x':False})


def test_bool_is_not_number_and_strict_eq():
    assert not evaluate_condition(leaf(value=1), {'x': True})
    assert not evaluate_condition(leaf(op='gt',value=0), {'x': True})
    assert not evaluate_condition(leaf(op='eq',value=True), {'x': 1})


def test_in_not_in_strict_element_types_and_empty_lists():
    assert not evaluate_condition(leaf(op='in',value=[1]), {'x': True})
    assert evaluate_condition(leaf(op='not_in',value=[]), {'x': 1})
    assert not evaluate_condition(leaf(op='in',value=[]), {'x': 1})


def test_contains_any_nfc_casefold_and_empty_string():
    composed = 'CAFÉ'
    decomposed = unicodedata.normalize('NFD', 'café')
    assert evaluate_condition(leaf(op='contains_any',value=[decomposed]), {'x':composed})
    assert evaluate_condition(leaf(op='contains_any',value=['']), {'x':'present'})
    assert not evaluate_condition(leaf(op='contains_any',value=[]), {'x':'abc'})
    assert not evaluate_condition(leaf(op='contains_any',value=[1]), {'x':'abc'})


def test_nested_groups_empty_semantics_and_negation():
    assert evaluate_condition({'all':[]},{})
    assert not evaluate_condition({'any':[]},{})
    assert evaluate_condition({'not':{'all':[]}}, {}) is False
    tree={'all':[leaf(value=1), {'any':[leaf(value=2), {'not':leaf(value=3)}]}]}
    assert evaluate_condition(tree, {'x':1})


def test_priority_tie_id_order_last_match_wins_stop_false():
    rules=[
      {'id':'z','priority':1,'enabled':True,'when':leaf(value=1),'then':{'decision':'HOLD','reason':'MULE_ACTIVITY'},'stop':False},
      {'id':'a','priority':1,'enabled':True,'when':leaf(value=1),'then':{'decision':'DECLINE','reason':'CARD_TESTING'},'stop':False},
    ]
    out=evaluate_rules(rules, {'x':1}, {'decision':'APPROVE','reason':'NONE'})
    assert out['matched_rules']==['a','z']
    assert out['decision']=='HOLD'
    assert out['reason_codes']==['CARD_TESTING','MULE_ACTIVITY']


def test_stop_true_stops_only_when_rule_matches():
    rules=[
      {'id':'first','priority':1,'enabled':True,'when':leaf(value=2),'then':{'decision':'DECLINE','reason':'ACCOUNT_TAKEOVER','freeze':True},'stop':True},
      {'id':'second','priority':2,'enabled':True,'when':leaf(value=1),'then':{'decision':'HOLD','reason':'MULE_ACTIVITY'},'stop':False},
    ]
    out=evaluate_rules(rules, {'x':1}, {'decision':'APPROVE','reason':'NONE'})
    assert out['matched_rules']==['second']
    assert out['decision']=='HOLD'
    rules[0]['when']=leaf(value=1)
    out=evaluate_rules(rules, {'x':1}, {'decision':'APPROVE','reason':'NONE'})
    assert out['matched_rules']==['first']
    assert out['decision']=='DECLINE' and out['freeze'] is True


def test_disabled_rule_does_not_match_or_add_fact_to_read_set():
    rules=[{'id':'off','priority':0,'enabled':False,'when':leaf('secret'),'then':{'decision':'DECLINE','reason':'NONE'},'stop':True}]
    out=evaluate_rules(rules, {'secret':1}, {'decision':'APPROVE','reason':'NONE'})
    assert out['matched_rules']==[]
    assert out['facts_read']==[]
    assert out['reason_codes']==['NONE']


def test_fact_read_set_static_includes_nested_leaves_and_enabled_only():
    rules=[{'id':'r','priority':1,'enabled':True,'when':{'all':[leaf('a'),{'not':leaf('b')}]},'then':{'decision':'HOLD','reason':'NONE'},'stop':False}]
    out=evaluate_rules(rules, {'a':1}, {'decision':'APPROVE','reason':'NONE'})
    assert out['facts_read']==['a','b']