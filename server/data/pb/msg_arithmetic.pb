
Ô)
message/msg_arithmetic.protoproto_csmsgmessage/error_code.protoobject/arithmetic.protomessage/define.protomessage/sync.proto"
CS_ATH_Detail"õ
SC_ATH_Detail8
data (2$.proto_csmsg.SC_ATH_Detail.DataEntryRdata;
slots (2%.proto_csmsg.SC_ATH_Detail.SlotsEntryRslots
failure (RfailureE
autoDeco (2).proto_object.ArithmeticAutoDecompositionRautoDecoD
heroSlot (2(.proto_csmsg.SC_ATH_Detail.HeroSlotEntryRheroSlot
	batchSize (R	batchSizeK
reconsitution (2%.proto_object.ArithmeticReconsitutionRreconsitutionC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffU
	DataEntry
key (Rkey2
value (2.proto_object.ArithmeticElemRvalue:8Z

SlotsEntry
key (Rkey6
value (2 .proto_object.ArithmeticSlotElemRvalue:8c
HeroSlotEntry
key (Rkey<
value (2&.proto_object.ArithmeticGroup.slotInfoRvalue:8"¤
CS_ATH_AthRefillOp
heroId (RheroId
slotIdx (RslotIdx
uid (Ruid
gridId (RgridIdF
oldMove (2,.proto_csmsg.CS_ATH_AthRefillOp.OldMoveEntryRoldMove.
op (2.proto_csmsg.AthRefillOperatorRop:
OldMoveEntry
key (Rkey
value (Rvalue:8"ƒ
SC_ATH_AthRefillOp(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"'
CS_ATH_AthUninstall
uid (Ruid"„
SC_ATH_AthUninstall(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"°
CS_ATH_SlotUpgrade
heroId (RheroId
slotId (RslotId=
item (2).proto_csmsg.CS_ATH_SlotUpgrade.ItemEntryRitem:
ath (2(.proto_csmsg.CS_ATH_SlotUpgrade.AthEntryRath7
	ItemEntry
key (Rkey
value (Rvalue:86
AthEntry
key (Rkey
value (Rvalue:8"ƒ
SC_ATH_SlotUpgrade(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"L
CS_ATH_AthOptimize
uid (Ruid
idx (Ridx
sect (Rsect"µ
SC_ATH_AthOptimize(
ret (2.proto_csmsg.ErrorCodeRret
failure (Rfailure
result (RresultC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff""
CS_ATH_AthLock
uid (Ruid"
SC_ATH_AthLock(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"]
CS_Ath_AutoDecoSettingC
setting (2).proto_object.ArithmeticAutoDecompositionRsetting"‡
SC_Ath_AutoDecoSetting(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"Š
CS_ATH_OneKeyDeco<
uids (2(.proto_csmsg.CS_ATH_OneKeyDeco.UidsEntryRuids7
	UidsEntry
key (Rkey
value (Rvalue:8"ù
SC_ATH_OneKeyDeco(
ret (2.proto_csmsg.ErrorCodeRret<
data (2(.proto_csmsg.SC_ATH_OneKeyDeco.DataEntryRdataC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff7
	DataEntry
key (Rkey
value (Rvalue:8"7
CS_ATH_Move
uid (Ruid
gridId (RgridId"|
SC_ATH_Move(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"b
CS_ATH_OneKeyInstall
heroId (RheroId2
slots (2.proto_object.ArithmeticSlotRslots"…
SC_ATH_OneKeyInstall(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"J
CS_ATH_OneKeyUninstall
heroId (RheroId
slotIds (RslotIds"‡
SC_ATH_OneKeyUninstall(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"ï
SC_ATH_DetailBatch=
data (2).proto_csmsg.SC_ATH_DetailBatch.DataEntryRdataC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffU
	DataEntry
key (Rkey2
value (2.proto_object.ArithmeticElemRvalue:8"r
CS_ATH_ReconsitutionExec
aimUid (RaimUid

dogFoodUid (R
dogFoodUid

totalTimes (R
totalTimes"Ö
SC_ATH_ReconsitutionExec(
ret (2.proto_csmsg.ErrorCodeRretK
reconsitution (2%.proto_object.ArithmeticReconsitutionRreconsitutionC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"F
CS_ATH_AffixLockUnlock
uid (Ruid
affixIdx (RaffixIdx"‡
SC_ATH_AffixLockUnlock(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff",
CS_ATH_ReconsitutionSave
idx (Ridx"‰
SC_ATH_ReconsitutionSave(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"
CS_ATH_ReconsitutionDrop"‰
SC_ATH_ReconsitutionDrop(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff"%
CS_ATH_Stat
heroId (RheroId"Š
SC_ATH_Stat(
ret (2.proto_csmsg.ErrorCodeRret3
slots (2.proto_csmsg.SC_ATH_Stat.slotRslots,
elem
id (Rid
ratio (Rration
slot1
suit (2.proto_csmsg.SC_ATH_Stat.elemRsuit3
affix (2.proto_csmsg.SC_ATH_Stat.elemRaffix"S
CS_ATH_Sign
uid (Ruid
heroId (RheroId
affixIdx (RaffixIdx"|
SC_ATH_Sign(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffBZproto/proto_csmsgbproto3