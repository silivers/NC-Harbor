
§
object/store.protoproto_objectobject/counter.proto"
RefreshableStoreShelf
id (Rid
shelfIdx (RshelfIdx
goodId (RgoodId
	purchases (R	purchases
order (Rorder"Ê
RefreshableStore
id (RidE
shelves (2+.proto_object.RefreshableStore.ShelvesEntryRshelves_
ShelvesEntry
key (Rkey9
value (2#.proto_object.RefreshableStoreShelfRvalue:8",
NormalStoreShelf
shelfId (RshelfId"u
TimesStoreShelf
shelfId (RshelfId
	purchases (R	purchases*
historyPurchases (RhistoryPurchases"À
	HeroStore
storeId (RstoreId>
shelves (2$.proto_object.HeroStore.ShelvesEntryRshelvesY
ShelvesEntry
key (Rkey3
value (2.proto_object.TimesStoreShelfRvalue:8"Å
NormalStore
storeId (RstoreId@
shelves (2&.proto_object.NormalStore.ShelvesEntryRshelvesZ
ShelvesEntry
key (Rkey4
value (2.proto_object.NormalStoreShelfRvalue:8"š
ResourrceStore
storeId (RstoreIdC
shelves (2).proto_object.ResourrceStore.ShelvesEntryRshelves4
counter (2.proto_object.CounterGroupRcounter
version (RversionY
ShelvesEntry
key (Rkey3
value (2.proto_object.TimesStoreShelfRvalue:8"¢

StoreGroupi
refreshableStoreGroup (23.proto_object.StoreGroup.RefreshableStoreGroupEntryRrefreshableStoreGroupZ
normalStoreGroup (2..proto_object.StoreGroup.NormalStoreGroupEntryRnormalStoreGroup2
normal (2.proto_object.CounterGroupRnormal4
refresh (2.proto_object.CounterGroupRrefreshT
heroStoreGroup (2,.proto_object.StoreGroup.HeroStoreGroupEntryRheroStoreGroup`
resourceStoreGroup (20.proto_object.StoreGroup.ResourceStoreGroupEntryRresourceStoreGroup 
replenished (Rreplenishedh
RefreshableStoreGroupEntry
key (Rkey4
value (2.proto_object.RefreshableStoreRvalue:8^
NormalStoreGroupEntry
key (Rkey/
value (2.proto_object.NormalStoreRvalue:8Z
HeroStoreGroupEntry
key (Rkey-
value (2.proto_object.HeroStoreRvalue:8c
ResourceStoreGroupEntry
key (Rkey2
value (2.proto_object.ResourrceStoreRvalue:8BZproto/proto_objectbproto3