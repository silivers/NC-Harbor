
ƒ
message/msg_store.protoproto_csmsgmessage/error_code.protomessage/sync.proto"Ê
CommonStoreShelf
shelfId (RshelfId
itemId (RitemId
itemNum (RitemNum
payType (RpayType
discount (Rdiscount
	FreshType (R	FreshType
	purchases (R	purchases
freshTm (RfreshTm
	hasDouble	 (R	hasDouble
order
 (Rorder*
historyPurchases (RhistoryPurchases"ù
CommonStore
storeId (RstoreId6
data (2".proto_csmsg.CommonStore.DataEntryRdata

freshCount (R
freshCount 
freeFreshTm (RfreeFreshTmV
	DataEntry
key (Rkey3
value (2.proto_csmsg.CommonStoreShelfRvalue:8"+
CS_STORE_Detail
storeId (RstoreId"®
SC_STORE_Detail(
ret (2.proto_csmsg.ErrorCodeRret,
data (2.proto_csmsg.CommonStoreRdataC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"Y
CS_STORE_Purchase
storeId (RstoreId
shelfId (RshelfId
cnt (Rcnt"µ
SC_STORE_Purchase(
ret (2.proto_csmsg.ErrorCodeRret1
data (2.proto_csmsg.CommonStoreShelfRdataC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"Ä
CS_STORE_Purchase_Batch
storeId (RstoreIdQ
	shelf2Cnt (23.proto_csmsg.CS_STORE_Purchase_Batch.Shelf2CntEntryR	shelf2Cnt<
Shelf2CntEntry
key (Rkey
value (Rvalue:8"»
SC_STORE_Purchase_Batch(
ret (2.proto_csmsg.ErrorCodeRret1
data (2.proto_csmsg.CommonStoreShelfRdataC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"*
CS_STORE_Fresh
storeId (RstoreId"­
SC_STORE_Fresh(
ret (2.proto_csmsg.ErrorCodeRret,
data (2.proto_csmsg.CommonStoreRdataC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff")
CS_STORE_Recharge
payId (RpayId"=
SC_STORE_Recharge(
ret (2.proto_csmsg.ErrorCodeRret"Š
SC_Store_Recharge_Ntf,
data (2.proto_csmsg.CommonStoreRdataC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffBZproto/proto_csmsgbproto3