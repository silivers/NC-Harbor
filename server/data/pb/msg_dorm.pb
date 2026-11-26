
ù'
message/msg_dorm.protoproto_csmsgmessage/error_code.protoobject/dorm.protomessage/sync.proto"Ê
PrefabUpdateO
prefabUpdate (2+.proto_csmsg.PrefabUpdate.PrefabUpdateEntryRprefabUpdateO
prefabDelete (2+.proto_csmsg.PrefabUpdate.PrefabDeleteEntryRprefabDeleteW
PrefabUpdateEntry
key (Rkey,
value (2.proto_object.DormRoomRvalue:8?
PrefabDeleteEntry
key (Rkey
value (Rvalue:8"]
CS_DORM_RoomDecomposition
houseId (RhouseId
param (Rparam
pos (Rpos"¹
SC_DORM_RoomDecomposition(
ret (2.proto_csmsg.ErrorCodeRret-
data (2.proto_csmsg.PrefabUpdateRdataC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"0
CS_DORM_DormPurchase
houseId (RhouseId"…
SC_DORM_DormPurchase(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"·
CS_DORM_HouseEdit
houseId (RhouseIdK
	posResult (2-.proto_csmsg.CS_DORM_HouseEdit.PosResultEntryR	posResultE
newRoom (2+.proto_csmsg.CS_DORM_HouseEdit.NewRoomEntryRnewRoomW
installPrefab (21.proto_csmsg.CS_DORM_HouseEdit.InstallPrefabEntryRinstallPrefab6
behavior
store (Rstore
param (Rparame
PosResultEntry
key (Rkey=
value (2'.proto_csmsg.CS_DORM_HouseEdit.behaviorRvalue:8:
NewRoomEntry
key (Rkey
value (Rvalue:8@
InstallPrefabEntry
key (Rkey
value (Rvalue:8"Ë
SC_DORM_HouseEdit(
ret (2.proto_csmsg.ErrorCodeRret-
data (2.proto_csmsg.PrefabUpdateRdataC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff
comfort (Rcomfort"
CS_DORM_GlobalDetail"…
SC_DORM_GlobalDetailB
house (2,.proto_csmsg.SC_DORM_GlobalDetail.HouseEntryRhouseE
prefab (2-.proto_csmsg.SC_DORM_GlobalDetail.PrefabEntryRprefab
comfort (RcomfortC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffK
heroTalk (2/.proto_csmsg.SC_DORM_GlobalDetail.HeroTalkEntryRheroTalk$
RewardsRecord (RRewardsRecord-
visit (2.proto_object.DormVisitRvisitQ

HouseEntry
key (Rkey-
value (2.proto_object.DormHouseRvalue:8Q
PrefabEntry
key (Rkey,
value (2.proto_object.DormRoomRvalue:8;
HeroTalkEntry
key (Rkey
value (Rvalue:8"Ø
CS_DORM_RoomEdit
houseId (RhouseId
roomPos (RroomPos.
data (2.proto_object.DormRoomElemRdata
wallId (RwallId
floorId (RfloorId.
door (2.proto_object.DormRoomElemRdoor"›
SC_DORM_RoomEdit(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff
comfort (Rcomfort"Ž

BindUnBind
heroId (RheroId
houseId (RhouseId
roomPos (RroomPos
elemIdx (RelemIdx
bindHero (RbindHero"E
CS_DORM_BindUnbindHero+
data (2.proto_csmsg.BindUnBindRdata"Å
SC_DORM_BindUnbindHero(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff<
dormSync (2 .proto_object.DormBindUnbindSyncRdormSync"M
CS_DORM_OneKeyUnBindBindHeroes+
data (2.proto_csmsg.BindUnBindRdata"Í
SC_DORM_OneKeyUnBindBindHeroes(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff<
dormSync (2 .proto_object.DormBindUnbindSyncRdormSync"ˆ
CS_DORM_RenameRoom
houseId (RhouseId
roomPos (RroomPos
name (	Rname*
ioValidParseCode (RioValidParseCode"ƒ
SC_DORM_RenameRoom(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"[
CS_DORM_RoomExchangePos
houseId (RhouseId
posA (RposA
posB (RposB"ˆ
SC_DORM_RoomExchangePos(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"D
CS_DORM_SaveHeroTalk
heroId (RheroId
index (Rindex"…
SC_DORM_SaveHeroTalk(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff",
CS_DORM_PickConfortRewards
id (Rid"‹
SC_DORM_PickConfortRewards(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"F
SC_DORM_SystemOpenNtf-
brief (2.proto_object.DormBriefRbrief"
CS_DORM_BriefDetailWhenUnlock"Ã
SC_DORM_BriefDetailWhenUnlock-
brief (2.proto_object.DormBriefRbriefC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffW
	newUnlock (29.proto_csmsg.SC_DORM_BriefDetailWhenUnlock.NewUnlockEntryR	newUnlockU
NewUnlockEntry
key (Rkey-
value (2.proto_object.DormHouseRvalue:8"°
CS_DORM_HouseRoomBindUnbind@
op (20.proto_csmsg.CS_DORM_HouseRoomBindUnbind.OpEntryRop
houseId (RhouseId5
OpEntry
key (Rkey
value (Rvalue:8"Œ
SC_DORM_HouseRoomBindUnbind(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffBZproto/proto_csmsgbproto3