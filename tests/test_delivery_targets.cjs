const assert = require('node:assert/strict');
const {test} = require('node:test');
const {supplementDeliveryIndex} = require('../web/js/state.js');

test('seat receipt records reflect sent, failed and replied states without private participants', () => {
  const {supplementRecipients} = require('../web/js/state.js');
  const sent = {id:5, participant_id:'writer1', actor:'provider', supplement_ids:[3], invoked_ms:4};
  const entries = supplementRecipients([
    {...sent, status:'completed'},
    {...sent, id:6, participant_id:'writer2', status:'failed'},
    {...sent, id:7, participant_id:'review', status:'running'},
    {...sent, id:8, participant_id:'private', visibility:'private', status:'completed'},
  ]).get(3);
  assert.deepEqual(entries.map(e => [e.seat, e.status]), [['writer1','replied'],['writer2','failed'],['review','included']]);
});

test('writer is pending even if another seat received its supplement', () => {
  const pending = [{id:7, targets:['writer']}];
  const runs = [{actor:'reviewer', supplement_ids:[7], invoked_ms:3, status:'completed'}];
  const status = supplementDeliveryIndex(runs, pending, 1, false);
  assert.equal(status({id:7,event_type:'user_interjection'}), 'pending');
  assert.equal(status({id:7,event_type:'workflow_seat_note'}), 'pending');
});
