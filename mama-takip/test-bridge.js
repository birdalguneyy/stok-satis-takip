const assert=require('node:assert/strict');
const {sales}=require('../electron/mama-bridge');
const row={entry_type:'sale',id:7,sold_at:'2026-12-18 12:00:00',payment_method:'veresiye',paid_amount:0};
assert.deepEqual(sales([row]),[{id:7,sold_at:row.sold_at}]);
for(const patch of [{entry_type:'collection'},{status:'cancelled'},{channel:'online'},{is_queued:true}])
 assert.deepEqual(sales([{...row,...patch}]),[]);
console.log('5 OK');

