const assert=require('node:assert/strict');
const {sales}=require('../electron/mama-bridge');
const row={entry_type:'sale',id:7,sold_at:'2026-12-18 12:00:00',payment_method:'veresiye',paid_amount:0};
assert.deepEqual(sales([row]),[{id:7,sold_at:row.sold_at}]);
for(const patch of [{entry_type:'collection'},{status:'cancelled'},{channel:'online'},{is_queued:true}])
 assert.deepEqual(sales([{...row,...patch}]),[]);
console.log('5 OK');
const {rounds}=require('../electron/mama-bridge');
const times=['08:30','12:00','20:00'];
const check=(h,s={})=>rounds('2026-12-18T'+h,times,s);
assert.equal(check('08:29').length,0);
assert.equal(check('08:30')[0].left.length,3);
assert.equal(check('12:00').length,2);
assert.equal(check('20:00').length,3);
assert.equal(check('20:00',{'2026-12-18-0':[0,1,2]})[0].left.length,0);
assert.equal(check('20:00',{'2026-12-18-1':[1]})[1].left.length,2);
console.log('rounds OK')
