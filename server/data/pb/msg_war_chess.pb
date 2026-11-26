
öÇ
message/msg_war_chess.protoproto_csmsgmessage/error_code.protomessage/sync.protoobject/war_chess.protomessage/define.protoobject/input_cmd.protoobject/battle_role.proto"‘
CS_WarChess_SingleStart

warChessId (R
warChessId$
challengeMode (RchallengeMode(
challengeQuests (RchallengeQuestsI
warChessType (2%.proto_object.WarChessBriefDetailTypeRwarChessType"z
SC_WarChess_SingleStart(
ret (2.proto_csmsg.ErrorCodeRret5
warChess (2.proto_object.WarChessOutRwarChess"Ö
CS_WarChess_FreshFormation4
identify (2.proto_object.WCIdentifyRidentify6
formInfo (2.proto_csmsg.formationInfoRformInfo*
fromFormationIdx (RfromFormationIdx
powerNum (RpowerNum1
assist (2.proto_csmsg.officeAssistRassist"F
SC_WarChess_FreshFormation(
ret (2.proto_csmsg.ErrorCodeRret"u
CS_WarChess_MoveTo4
identify (2.proto_object.WCIdentifyRidentify)
wcPos (2.proto_object.WCPosRwcPos">
SC_WarChess_MoveTo(
ret (2.proto_csmsg.ErrorCodeRret"Å
CS_WarChess_Interact4
identify (2.proto_object.WCIdentifyRidentify)
wcPos (2.proto_object.WCPosRwcPos
	entityCat (R	entityCat$
interactionId (RinteractionIdD
battleInteract (2.proto_object.BattleInteractRbattleInteract"@
SC_WarChess_Interact(
ret (2.proto_csmsg.ErrorCodeRret"π
CS_WarChess_Deploy4
identify (2.proto_object.WCIdentifyRidentify)
wcPos (2.proto_object.WCPosRwcPos
	entityCat (R	entityCat$
interactionId (RinteractionId">
SC_WarChess_Deploy(
ret (2.proto_csmsg.ErrorCodeRret"0
CS_WarChess_RoundStartSingle
wid (Rwid"b
SC_WarChess_RoundStartSingle(
ret (2.proto_csmsg.ErrorCodeRret
roundId (RroundId"K
SC_WarChess_BroadCastSync.
sync (2.proto_object.WarChessSyncRsync"q
SC_WarChess_BroadCastOver
win (RwinB

seasonData (2".proto_object.WarChessCastOverDataR
seasonData"™
SC_WarChess_StartSystem4
identify (2.proto_object.WCIdentifyRidentify
cat (RcatG
systemState (2%.proto_object.BattleField.SystemStateRsystemState"`
SC_WarChess_OverSystem4
identify (2.proto_object.WCIdentifyRidentify
cat (Rcat"Æ
SC_WarChess_SwitchingSystem4
identify (2.proto_object.WCIdentifyRidentify
cat (RcatG
systemState (2%.proto_object.BattleField.SystemStateRsystemState"Ñ
gameStartDeployElem)
wcPos (2.proto_object.WCPosRwcPos
	entityCat (R	entityCat$
interactionId (RinteractionId"À
gameStartFormationElem6
formInfo (2.proto_csmsg.formationInfoRformInfo*
fromFormationIdx (RfromFormationIdx
powerNum (RpowerNum1
assist (2.proto_csmsg.officeAssistRassist" 
WarChessGameStartElem4
identify (2.proto_object.WCIdentifyRidentifyA
	formation (2#.proto_csmsg.gameStartFormationElemR	formation8
deploy (2 .proto_csmsg.gameStartDeployElemRdeploy"s
CS_WarChess_GameStart
wid (RwidH
gameStartInfo (2".proto_csmsg.WarChessGameStartElemRgameStartInfo"A
SC_WarChess_GameStart(
ret (2.proto_csmsg.ErrorCodeRret"Å
CS_WarChess_BattleSystem_Settle4
identify (2.proto_object.WCIdentifyRidentify
win (RwinM
roles (27.proto_csmsg.CS_WarChess_BattleSystem_Settle.RolesEntryRroles,
misc (2.proto_object.SettleMiscRmisc/
valid (2.proto_object.SettleValidRvalid
hmp (Rhmp
mp (Rmp
tdmp	 (RtdmpS
monster
 (29.proto_csmsg.CS_WarChess_BattleSystem_Settle.MonsterEntryRmonster$
hurtMonsterHp (RhurtMonsterHp*
bossDamagePecent (RbossDamagePecent

eplGoldNum (R
eplGoldNum>
RoleElem"
coordination (Rcoordination
hp (Rhpo

RolesEntry
key (RkeyK
value (25.proto_csmsg.CS_WarChess_BattleSystem_Settle.RoleElemRvalue:8:
MonsterEntry
key (Rkey
value (Rvalue:8"m
SC_WarChess_BattleSystem_Settle(
ret (2.proto_csmsg.ErrorCodeRret 
systemState (RsystemState"~
"CS_WarChess_BattleSystem_SelectAlg4
identify (2.proto_object.WCIdentifyRidentify
idx (Ridx
tid (Rtid"p
"SC_WarChess_BattleSystem_SelectAlg(
ret (2.proto_csmsg.ErrorCodeRret 
systemState (RsystemState"X
 CS_WarChess_BattleSystem_DropAlg4
identify (2.proto_object.WCIdentifyRidentify"L
 SC_WarChess_BattleSystem_DropAlg(
ret (2.proto_csmsg.ErrorCodeRret"[
#CS_WarChess_BattleSystem_RefreshAlg4
identify (2.proto_object.WCIdentifyRidentify"â
#SC_WarChess_BattleSystem_RefreshAlg(
ret (2.proto_csmsg.ErrorCodeRret
algList (RalgList

refeshTime (R
refeshTime"U
CS_WarChess_BattleSystem_Quit4
identify (2.proto_object.WCIdentifyRidentify"I
SC_WarChess_BattleSystem_Quit(
ret (2.proto_csmsg.ErrorCodeRret"a
)CS_WarChess_BattleSystem_BackBeforeBattle4
identify (2.proto_object.WCIdentifyRidentify"å
)SC_WarChess_BattleSystem_BackBeforeBattle5
warChess (2.proto_object.WarChessOutRwarChess(
ret (2.proto_csmsg.ErrorCodeRret"
#CS_WarChess_BattleSystem_UpdateData4
identify (2.proto_object.WCIdentifyRidentifyW
monster (2=.proto_csmsg.CS_WarChess_BattleSystem_UpdateData.MonsterEntryRmonster:
MonsterEntry
key (Rkey
value (Rvalue:8"O
#SC_WarChess_BattleSystem_UpdateData(
ret (2.proto_csmsg.ErrorCodeRret"}
!CS_WarChess_StoreSystem_SelectAlg4
identify (2.proto_object.WCIdentifyRidentify
idx (Ridx
tid (Rtid"M
!SC_WarChess_StoreSystem_SelectAlg(
ret (2.proto_csmsg.ErrorCodeRret"T
CS_WarChess_StoreSystem_Quit4
identify (2.proto_object.WCIdentifyRidentify"H
SC_WarChess_StoreSystem_Quit(
ret (2.proto_csmsg.ErrorCodeRret"|
CS_WarChess_StoreSystem_Sale4
identify (2.proto_object.WCIdentifyRidentify
tid (Rtid
algId (RalgId"H
SC_WarChess_StoreSystem_Sale(
ret (2.proto_csmsg.ErrorCodeRret"W
CS_WarChess_StoreSystem_Refresh4
identify (2.proto_object.WCIdentifyRidentify"î
SC_WarChess_StoreSystem_Refresh(
ret (2.proto_csmsg.ErrorCodeRretG
storeSystemData (2.proto_object.StoreSystemDataRstoreSystemData"|
$CS_WarChess_StoreSystem_ExchangeItem4
identify (2.proto_object.WCIdentifyRidentify

costItemId (R
costItemId"¿
$SC_WarChess_StoreSystem_ExchangeItem(
ret (2.proto_csmsg.ErrorCodeRret

costItemid (R
costItemid
	getItemid (R	getItemid
costNum (RcostNum
getNum (RgetNum"l
"CS_WarChess_StoreSystem_SelectBuff4
identify (2.proto_object.WCIdentifyRidentify
idx (Ridx"N
"SC_WarChess_StoreSystem_SelectBuff(
ret (2.proto_csmsg.ErrorCodeRret"
CS_WarChess_BoxSystem_SelectAlg4
identify (2.proto_object.WCIdentifyRidentify
tid (Rtid
index (Rindex"K
SC_WarChess_BoxSystem_SelectAlg(
ret (2.proto_csmsg.ErrorCodeRret"U
CS_WarChess_BoxSystem_DropAlg4
identify (2.proto_object.WCIdentifyRidentify"I
SC_WarChess_BoxSystem_DropAlg(
ret (2.proto_csmsg.ErrorCodeRret"X
 CS_WarChess_BoxSystem_RefreshAlg4
identify (2.proto_object.WCIdentifyRidentify"Ü
 SC_WarChess_BoxSystem_RefreshAlg(
ret (2.proto_csmsg.ErrorCodeRret
algList (RalgList

refeshTime (R
refeshTime"l
CS_WarChess_EventSystem_Select4
identify (2.proto_object.WCIdentifyRidentify
index (Rindex"ì
SC_WarChess_EventSystem_Select(
ret (2.proto_csmsg.ErrorCodeRretG
eventSystemData (2.proto_object.EventSystemDataReventSystemData"É
#CS_WarChess_AlgDiscardSystem_Select4
identify (2.proto_object.WCIdentifyRidentify
tid (Rtid
algId (RalgId"O
#SC_WarChess_AlgDiscardSystem_Select(
ret (2.proto_csmsg.ErrorCodeRret"Y
!CS_WarChess_AlgDiscardSystem_Quit4
identify (2.proto_object.WCIdentifyRidentify"M
!SC_WarChess_AlgDiscardSystem_Quit(
ret (2.proto_csmsg.ErrorCodeRret"w
-CS_WarChess_AlgDiscardSystem_PurchaseAlgLimit4
identify (2.proto_object.WCIdentifyRidentify
tid (Rtid"Y
-SC_WarChess_AlgDiscardSystem_PurchaseAlgLimit(
ret (2.proto_csmsg.ErrorCodeRret"Ö
)CS_WarChess_SelectTeamForAlgSystem_Select4
identify (2.proto_object.WCIdentifyRidentify
tid (Rtid
idx (Ridx"{
)SC_WarChess_SelectTeamForAlgSystem_Select(
ret (2.proto_csmsg.ErrorCodeRret$
remainAlgList (RremainAlgList"_
'CS_WarChess_SelectTeamForAlgSystem_Quit4
identify (2.proto_object.WCIdentifyRidentify"S
'SC_WarChess_SelectTeamForAlgSystem_Quit(
ret (2.proto_csmsg.ErrorCodeRret"Õ
WarChessSettleDataE
rewards (2+.proto_csmsg.WarChessSettleData.rewardsElemRrewards(
challengeQuests (RchallengeQuests≈
rewardsElem[

firstClear (2;.proto_csmsg.WarChessSettleData.rewardsElem.FirstClearEntryR
firstCleard
normalRewards (2>.proto_csmsg.WarChessSettleData.rewardsElem.NormalRewardsEntryRnormalRewardsm
challengeRewards (2A.proto_csmsg.WarChessSettleData.rewardsElem.ChallengeRewardsEntryRchallengeRewardsv
stmStorePickRewards (2D.proto_csmsg.WarChessSettleData.rewardsElem.StmStorePickRewardsEntryRstmStorePickRewards=
FirstClearEntry
key (Rkey
value (Rvalue:8@
NormalRewardsEntry
key (Rkey
value (Rvalue:8C
ChallengeRewardsEntry
key (Rkey
value (Rvalue:8F
StmStorePickRewardsEntry
key (Rkey
value (Rvalue:8"Ü
CS_WarChess_Settle4
identify (2.proto_object.WCIdentifyRidentify:
pickInfo (2.proto_object.stmStorePickInfoRpickInfo"Í
SC_WarChess_Settle(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiff3
data (2.proto_csmsg.WarChessSettleDataRdata,
nextWarChessLobby (RnextWarChessLobby:
RoomData (2.proto_object.WarChessRoomDataRRoomDataF

seasonData (2&.proto_object.WarChessSeasonSettleDataR
seasonData"_
CS_WarChess_DetailI
warChessType (2%.proto_object.WarChessBriefDetailTypeRwarChessType"m
SC_WarChess_Detail-
data (2.proto_object.WarChessOutRdata(
ret (2.proto_csmsg.ErrorCodeRret"N
CS_WarChess_Quit:
pickInfo (2.proto_object.stmStorePickInfoRpickInfo"˛
SC_WarChess_Quit(
ret (2.proto_csmsg.ErrorCodeRretC
syncUpdateDiff (2.proto_csmsg.SyncUpdateDiffRsyncUpdateDiffF

seasonData (2&.proto_object.WarChessSeasonSettleDataR
seasonData3
data (2.proto_csmsg.WarChessSettleDataRdata"
CS_WarChess_Brief_Detail"Y
SC_WarChess_Brief_Detail=
detail (2%.proto_object.WarChessBriefDetailElemRdetail"W
CS_WarChess_RayCastSystem_Start4
identify (2.proto_object.WCIdentifyRidentify"é
SC_WarChess_RayCastSystem_Start(
ret (2.proto_csmsg.ErrorCodeRretA
raySystemData (2.proto_object.RaySystemDataRraySystemData"V
CS_WarChess_RayCastSystem_Quit4
identify (2.proto_object.WCIdentifyRidentify"J
SC_WarChess_RayCastSystem_Quit(
ret (2.proto_csmsg.ErrorCodeRret"K
CS_WarChess_UniqueRewardBrief*
warChessConfigId (RwarChessConfigId"ÿ
SC_WarChess_UniqueRewardBrief(
ret (2.proto_csmsg.ErrorCodeRretQ
records (27.proto_csmsg.SC_WarChess_UniqueRewardBrief.RecordsEntryRrecords:
RecordsEntry
key (Rkey
value (Rvalue:8"K
CS_WarChess_ResetTheRound
wid (Rwid
	backRound (R	backRound"|
SC_WarChess_ResetTheRound(
ret (2.proto_csmsg.ErrorCodeRret5
warChess (2.proto_object.WarChessOutRwarChess"∏
CS_WarChess_EnterWarChessLobby*
warChessSeasonId (RwarChessSeasonId(
warChessTowerId (RwarChessTowerId
newStart (RnewStart$
environmentId (RenvironmentId"”
SC_WarChess_EnterWarChessLobby(
ret (2.proto_csmsg.ErrorCodeRret:
RoomData (2.proto_object.WarChessRoomDataRRoomDataK
backLobbyReMainData (2.proto_object.WarChessOutRbackLobbyReMainData"ì
CS_WarChess_WarChessExchangePos4
identify (2.proto_object.WCIdentifyRidentify:
identifyEnd (2.proto_object.WCIdentifyRidentifyEnd"K
SC_WarChess_WarChessExchangePos(
ret (2.proto_csmsg.ErrorCodeRret"ú
CS_WarChess_GlobalInteract4
identify (2.proto_object.WCIdentifyRidentify 
eventPoolId (ReventPoolId&
inBattleSystem (RinBattleSystem"è
SC_WarChess_GlobalInteract(
ret (2.proto_csmsg.ErrorCodeRretG
eventSystemData (2.proto_object.EventSystemDataReventSystemData"
CS_WarChess_GetSeasonBackup"â
SC_WarChess_GetSeasonBackup(
ret (2.proto_csmsg.ErrorCodeRret@

backUpData (2 .proto_object.WarChessSeasonElemR
backUpData"X
CS_WarChess_SeasonBackupChoice6
warChessSeasonbackUpId (RwarChessSeasonbackUpId"Å
SC_WarChess_SeasonBackupChoice(
ret (2.proto_csmsg.ErrorCodeRret5
warChess (2.proto_object.WarChessOutRwarChess"U
CS_WarChess_SetSeasonBackup6
warChessSeasonbackUpId (RwarChessSeasonbackUpId"G
SC_WarChess_SetSeasonBackup(
ret (2.proto_csmsg.ErrorCodeRret"∆
 CS_WarChess_Event_FreshFormation4
identify (2.proto_object.WCIdentifyRidentifyQ
heroes (29.proto_csmsg.CS_WarChess_Event_FreshFormation.HeroesEntryRheroes*
fromFormationIdx (RfromFormationIdx
powerNum (RpowerNum
cancel (Rcancel9
HeroesEntry
key (Rkey
value (Rvalue:8"L
 SC_WarChess_Event_FreshFormation(
ret (2.proto_csmsg.ErrorCodeRret"∫
 CS_WarChess_Event_StrategySelect4
identify (2.proto_object.WCIdentifyRidentify*
indexStrategyKey (RindexStrategyKey"
rewardMapKey (RrewardMapKey
tid (Rtid"L
 SC_WarChess_Event_StrategySelect(
ret (2.proto_csmsg.ErrorCodeRret"Y
!CS_WarChess_GlobalInteractTrigger4
identify (2.proto_object.WCIdentifyRidentify"M
!SC_WarChess_GlobalInteractTrigger(
ret (2.proto_csmsg.ErrorCodeRret"ô
 CS_WarChess_JumpSystemData_Start4
identify (2.proto_object.WCIdentifyRidentify
dir (Rdir-
movePos (2.proto_object.WCPosRmovePos"ı
 SC_WarChess_JumpSystemData_Start(
ret (2.proto_csmsg.ErrorCodeRret3

wcStartPos (2.proto_object.WCPosR
wcStartPos/
wcEndPos (2.proto_object.WCPosRwcEndPosA

systemType (2!.proto_object.JumpSystemStateTypeR
systemType"W
CS_WarChess_JumpSystemData_Quit4
identify (2.proto_object.WCIdentifyRidentify"K
SC_WarChess_JumpSystemData_Quit(
ret (2.proto_csmsg.ErrorCodeRret"W
CS_WarChess_JumpSystemData_Move4
identify (2.proto_object.WCIdentifyRidentify"K
SC_WarChess_JumpSystemData_Move(
ret (2.proto_csmsg.ErrorCodeRret"d
CS_WarChess_AvgOver
avgId (RavgId7
agvType (2.proto_object.WarChessAvgTypeRagvType"?
SC_WarChess_AvgOver(
ret (2.proto_csmsg.ErrorCodeRret"E
CS_WarChessSeasonRecord*
warChessSeasonId (RwarChessSeasonId"ã
SC_WarChessSeasonRecord(
ret (2.proto_csmsg.ErrorCodeRretF
seasonRecord (2".proto_object.WarChessSeasonRecordRseasonRecord"|
 CS_WarChess_OverReward_SelectAlg4
identify (2.proto_object.WCIdentifyRidentify
idx (Ridx
tid (Rtid"b
 SC_WarChess_OverReward_SelectAlg(
ret (2.proto_csmsg.ErrorCodeRret
state (Rstate"V
CS_WarChess_OverReward_DropAlg4
identify (2.proto_object.WCIdentifyRidentify"J
SC_WarChess_OverReward_DropAlg(
ret (2.proto_csmsg.ErrorCodeRret"Y
!CS_WarChess_OverReward_RefreshAlg4
identify (2.proto_object.WCIdentifyRidentify"á
!SC_WarChess_OverReward_RefreshAlg(
ret (2.proto_csmsg.ErrorCodeRret
algList (RalgList

refeshTime (R
refeshTime"G
CS_WarChess_Choice_Protocol
wid (Rwid
buffId (RbuffId"G
SC_WarChess_Choice_Protocol(
ret (2.proto_csmsg.ErrorCodeRret"{
CS_WarChess_MonsterPower4
identify (2.proto_object.WCIdentifyRidentify)
wcPos (2.proto_object.WCPosRwcPos"é
SC_WarChess_MonsterPower 
canSecSkill (RcanSecSkillO
monsters (23.proto_csmsg.SC_WarChess_MonsterPower.MonstersEntryRmonsters(
ret (2.proto_csmsg.ErrorCodeRretU
MonstersEntry
key (Rkey.
value (2.proto_object.BattleRoleRvalue:8"•
CS_WarChess_EventInBattle4
identify (2.proto_object.WCIdentifyRidentify 
eventPoolId (ReventPoolId0
beforeEventInBattle (RbeforeEventInBattle"é
SC_WarChess_EventInBattle(
ret (2.proto_csmsg.ErrorCodeRretG
eventSystemData (2.proto_object.EventSystemDataReventSystemData"r
$CS_WarChess_BattleSystem_ChoiceEvent4
identify (2.proto_object.WCIdentifyRidentify
index (Rindex"P
$SC_WarChess_BattleSystem_ChoiceEvent(
ret (2.proto_csmsg.ErrorCodeRretBZproto/proto_csmsgbproto3