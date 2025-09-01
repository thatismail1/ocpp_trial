import asyncio
import logging
from datetime import datetime
from ocpp.v16 import ChargePoint as cp
from ocpp.v16 import call_result
from ocpp.v16 import call
from ocpp.v16.enums import Action, RegistrationStatus, AuthorizationStatus, RemoteStartStopStatus
from ocpp.routing import on
from websockets.server import serve
import websockets
from meter_formatter import MeterValueFormatter
from api_sender import ApiSender
from performance_metrics import PerformanceMetrics
import time
from datetime import datetime, timezone
import csv
import json
import os

logging.basicConfig(level=logging.INFO)

class QuotaManager:
    def __init__(self, csv_path="users1.csv", usage_file="energy_usage.json"):
        self.csv_path = csv_path
        self.usage_file = usage_file
        self.users = {}
        self.energy_usage = {}
        self.active_transactions = {}  # Track ongoing transactions
        self.load_user_data()
        self.load_usage_data()

    def load_user_data(self):
        """Load user data from CSV including quotas."""
        self.users = {}
        try:
            with open(self.csv_path, mode='r') as file:
                reader = csv.DictReader(file)
                for row in reader:
                    tag = row["id_tag"].strip()
                    full_name = f"{row['header name'].strip()} {row['surname'].strip()}"
                    plan = "unlimited" if row["unlimited"].strip().upper() == "TRUE" else "limited"
                    
                    # Get quota from CSV (in kWh) - default to 30 kWh for limited users
                    quota_kwh = None
                    if plan == "limited":
                        quota_kwh = float(row.get("quota_kwh", 30.0)) if row.get("quota_kwh") and row.get("quota_kwh").strip() else 30.0
                    
                    self.users[tag] = {
                        "full_name": full_name,
                        "plan": plan,
                        "quota_kwh": quota_kwh  # None for unlimited users
                    }
            logging.info(f"Loaded {len(self.users)} users from {self.csv_path}")
        except Exception as e:
            logging.error(f"Error loading user data: {e}")

    def load_usage_data(self):
        """Load existing energy usage data."""
        try:
            if os.path.exists(self.usage_file):
                with open(self.usage_file, 'r') as f:
                    self.energy_usage = json.load(f)
            else:
                self.energy_usage = {}
            logging.info(f"Loaded energy usage data for {len(self.energy_usage)} users")
        except Exception as e:
            logging.error(f"Error loading usage data: {e}")
            self.energy_usage = {}

    def save_usage_data(self):
        """Save current energy usage to file."""
        try:
            with open(self.usage_file, 'w') as f:
                json.dump(self.energy_usage, f, indent=2)
        except Exception as e:
            logging.error(f"Error saving usage data: {e}")

    def get_user_info(self, id_tag):
        """Get user information and current usage."""
        user = self.users.get(id_tag)
        if not user:
            return None
        
        current_usage = self.energy_usage.get(id_tag, 0)
        remaining_quota = None
        
        if user["plan"] == "limited" and user["quota_kwh"] is not None:
            remaining_quota = max(0, user["quota_kwh"] - current_usage)
        
        return {
            "full_name": user["full_name"],
            "plan": user["plan"],
            "quota_kwh": user["quota_kwh"],
            "used_kwh": current_usage,
            "remaining_kwh": remaining_quota
        }

    def can_start_transaction(self, id_tag):
        """Check if user can start a new transaction."""
        user_info = self.get_user_info(id_tag)
        if not user_info:
            return False, "User not found"
        
        if user_info["plan"] == "unlimited":
            return True, "Unlimited plan"
        
        if user_info["remaining_kwh"] is None or user_info["remaining_kwh"] <= 0:
            return False, f"Quota exceeded. Used: {user_info['used_kwh']:.2f}kWh, Quota: {user_info['quota_kwh']:.2f}kWh"
        
        return True, f"Available quota: {user_info['remaining_kwh']:.2f}kWh"

    def start_transaction(self, transaction_id, id_tag, initial_meter_kwh):
        """Record transaction start."""
        self.active_transactions[transaction_id] = {
            "id_tag": id_tag,
            "start_meter": initial_meter_kwh,
            "start_time": datetime.now(timezone.utc).isoformat()
        }
        logging.info(f"[QUOTA] Transaction {transaction_id} started for {id_tag}")

    def update_transaction_usage(self, transaction_id, current_meter_kwh):
        """Update energy usage during transaction and check quota."""
        if transaction_id not in self.active_transactions:
            return False
        
        transaction = self.active_transactions[transaction_id]
        id_tag = transaction["id_tag"]
        energy_consumed = max(0, current_meter_kwh - transaction["start_meter"])
        
        # Get user info to check quota
        user_info = self.get_user_info(id_tag)
        if not user_info or user_info["plan"] == "unlimited":
            return False
        
        # Calculate total usage including current transaction
        base_usage = self.energy_usage.get(id_tag, 0)
        total_current_usage = base_usage + energy_consumed
        
        if user_info["quota_kwh"] and total_current_usage >= user_info["quota_kwh"]:
            logging.warning(f"[QUOTA] User {id_tag} has reached quota limit during transaction {transaction_id}")
            logging.warning(f"[QUOTA] Energy consumed this session: {energy_consumed:.3f}kWh, Total usage: {total_current_usage:.3f}kWh, Quota: {user_info['quota_kwh']:.3f}kWh")
            return True  # Indicate quota exceeded
        
        return False

    def end_transaction(self, transaction_id, final_meter_kwh):
        """Record transaction end and update usage."""
        if transaction_id not in self.active_transactions:
            return
        
        transaction = self.active_transactions[transaction_id]
        id_tag = transaction["id_tag"]
        energy_consumed = max(0, final_meter_kwh - transaction["start_meter"])
        
        # Update total usage
        if id_tag not in self.energy_usage:
            self.energy_usage[id_tag] = 0
        
        self.energy_usage[id_tag] += energy_consumed
        
        # Clean up transaction
        del self.active_transactions[transaction_id]
        
        # Save usage data
        self.save_usage_data()
        
        user_info = self.get_user_info(id_tag)
        logging.info(f"[QUOTA] Transaction {transaction_id} ended. User {id_tag} consumed {energy_consumed:.3f}kWh. Total usage: {self.energy_usage[id_tag]:.3f}kWh")
        
        if user_info and user_info["remaining_kwh"] is not None:
            logging.info(f"[QUOTA] Remaining quota for {id_tag}: {user_info['remaining_kwh']:.3f}kWh")

def load_user_data(csv_path):
    """Legacy function for backward compatibility."""
    quota_manager = QuotaManager(csv_path)
    return {tag: {"full_name": info["full_name"], "plan": info["plan"]} 
            for tag, info in quota_manager.users.items()}

class ChargePoint(cp):
    def __init__(self, id, connection, meter_formatter: MeterValueFormatter, api_sender: ApiSender, quota_manager: QuotaManager):
        super().__init__(id, connection)
        self.id = id
        self.heartbeat_interval = 60
        self.meter_formatter = meter_formatter
        self.api_sender = api_sender
        self.current_state = "Available"
        self._message_start_time = None
        self.quota_manager = quota_manager
        self.energy_unit_factor = 1  # Energy values are in kWh

    def convert_to_kwh(self, energy_value):
        """Convert energy value to kWh - values are already in kWh."""
        # Since you confirmed the unit is kWh, no conversion needed
        return float(energy_value)

    async def send_call(self, call):
        """Override to track message metrics."""
        try:
            self._message_start_time = time.time()
            response = await super().send_call(call)
            latency = time.time() - self._message_start_time
            self.api_sender.metrics.record_message_metrics(latency, is_sent=True)
            return response
        except Exception as e:
            if self._message_start_time:
                latency = time.time() - self._message_start_time
                self.api_sender.metrics.record_message_metrics(latency, is_sent=True, failed=True)
            raise e

    async def _handle_call(self, message):
        """Override to track message metrics."""
        try:
            start_time = time.time()
            response = await super()._handle_call(message)
            latency = time.time() - start_time
            self.api_sender.metrics.record_message_metrics(latency, is_sent=False)
            return response
        except Exception as e:
            self.api_sender.metrics.record_message_metrics(0, is_sent=False, failed=True)
            raise e

    async def stop_transaction_remotely(self, transaction_id):
        """Send RemoteStopTransaction command to the charger."""
        try:
            request = call.RemoteStopTransactionPayload(transaction_id=transaction_id)
            response = await self.send_call(request)
            logging.info(f"[REMOTE_STOP] Sent stop command for transaction {transaction_id}, Status: {response.status}")
            return response.status == RemoteStartStopStatus.accepted
        except Exception as e:
            logging.error(f"[REMOTE_STOP] Failed to stop transaction {transaction_id}: {e}")
            return False

    @on(Action.BootNotification)
    async def on_boot_notification(self, charging_station=None, charge_point_model=None, charge_point_vendor=None, **kwargs):
        """Handle BootNotification from Charge Point."""
        try:
            logging.info(f'Received boot notification from {self.id}')
            if charging_station:
                logging.info(f'Charge station: {charging_station}')
            if charge_point_model:
                logging.info(f'Model: {charge_point_model}')
            if charge_point_vendor:
                logging.info(f'Vendor: {charge_point_vendor}')

            return call_result.BootNotificationPayload(
                current_time=datetime.now(timezone.utc).isoformat(),
                interval=self.heartbeat_interval,
                status=RegistrationStatus.accepted
            )
        except Exception as e:
            logging.error(f'Error in boot notification: {e}')
            return call_result.BootNotificationPayload(
                current_time=datetime.now(timezone.utc).isoformat(),
                interval=self.heartbeat_interval,
                status=RegistrationStatus.accepted
            )

    @on(Action.Heartbeat)
    async def on_heartbeat(self):
        """Handle Heartbeat from Charge Point."""
        logging.info(f'Received heartbeat from {self.id}')
        return call_result.HeartbeatPayload(
            current_time=datetime.now(timezone.utc).isoformat()
        )

    @on(Action.MeterValues)
    async def on_meter_values(self, connector_id=None, meter_value=None, **kwargs):
        """Handle MeterValues from Charge Point with quota checking."""
        try:
            # Log raw incoming data
            logging.info(f'[METER] Received meter values from {self.id}')
            logging.info(f'[METER] Connector ID: {connector_id}')

            # Extract energy value for quota checking
            current_energy_kwh = None
            transaction_id = kwargs.get('transaction_id')
            
            if meter_value:
                for value in meter_value:
                    for val in value.get('sampledValue', []):
                        measurand = val.get('measurand', 'Energy.Active.Import.Register')
                        
                        if measurand in ['Energy.Active.Import.Register', 'Energy']:
                            try:
                                raw_energy = float(val.get('value', 0))
                                current_energy_kwh = self.convert_to_kwh(raw_energy)
                                logging.info(f'[METER] Energy reading: {current_energy_kwh:.3f}kWh')
                                
                            except (ValueError, TypeError) as e:
                                logging.error(f'[METER] Error parsing energy value: {e}')

            # Check active transactions for quota violations
            if current_energy_kwh is not None:
                transactions_to_stop = []
                
                # If we have a specific transaction ID, check only that one
                if transaction_id and transaction_id in self.quota_manager.active_transactions:
                    quota_exceeded = self.quota_manager.update_transaction_usage(transaction_id, current_energy_kwh)
                    if quota_exceeded:
                        transactions_to_stop.append(transaction_id)
                else:
                    # Check all active transactions
                    for tid, transaction in self.quota_manager.active_transactions.items():
                        quota_exceeded = self.quota_manager.update_transaction_usage(tid, current_energy_kwh)
                        if quota_exceeded:
                            transactions_to_stop.append(tid)
                
                # Stop transactions that exceeded quota
                for tid in transactions_to_stop:
                    logging.warning(f"[QUOTA] Stopping transaction {tid} due to quota exceeded")
                    await self.stop_transaction_remotely(tid)
            # Get username from active transaction
            user_name = "Unknown"
            if transaction_id and transaction_id in self.quota_manager.active_transactions:
                id_tag = self.quota_manager.active_transactions[transaction_id]["id_tag"]
                user_info = self.quota_manager.get_user_info(id_tag)
                if user_info:
                    user_name = user_info["full_name"]
            # Format meter values for API (with user name)
            try:
                formatted_data = self.meter_formatter.format_meter_values(
                    self.id,
                    {
                        "connectorId": connector_id,
                        "meterValue": meter_value,
                        **kwargs
                    },
                    user_name=user_name  # 👈 pass username here
                )
                formatted_data["chargerName"] = self.id

            except Exception as format_error:
                logging.error(f'[METER] Failed to format meter data: {str(format_error)}')
                return call_result.MeterValuesPayload()
            
            # Log formatted data
            logging.info(f'[METER] Formatted data:')
            logging.info(f'[METER] ID: {formatted_data["ID"]}')
            logging.info(f'[METER] Timestamp: {formatted_data["timestamp"]}')
            logging.info(f'[METER] Total Power: {formatted_data["totalPower"]}W')
            logging.info(f'[METER] Delivered Energy: {formatted_data["deliveredEnergy"]}Wh')
            
            # Send to API
            try:
                success = await self.api_sender.send_meter_data(formatted_data)
                if success:
                    logging.info(f'[METER] Successfully sent meter data to API')
                else:
                    logging.error(f'[METER] Failed to send meter data to API')
            except Exception as api_error:
                logging.error(f'[METER] API Error: {str(api_error)}')
            
            return call_result.MeterValuesPayload()
            
        except Exception as e:
            logging.error(f'[METER] Error processing meter values: {str(e)}')
            return call_result.MeterValuesPayload()

    @on(Action.Authorize)
    async def on_authorize(self, id_tag: str, **kwargs):
        logging.info(f"[AUTH] RFID Tag {id_tag} requesting authorization on station {self.id}")

        if self.id == "LIVOLTEK":
            user_info = self.quota_manager.get_user_info(id_tag)
            
            if user_info:
                can_charge, reason = self.quota_manager.can_start_transaction(id_tag)
                if can_charge:
                    status = AuthorizationStatus.accepted
                    logging.info(f"[AUTH] {id_tag} ({user_info['full_name']}) AUTHORIZED - {reason}")
                else:
                    status = AuthorizationStatus.invalid
                    logging.warning(f"[AUTH] {id_tag} ({user_info['full_name']}) DENIED - {reason}")
            else:
                status = AuthorizationStatus.invalid
                logging.warning(f"[AUTH] {id_tag} is NOT authorized - User not found")
        else:
            status = AuthorizationStatus.accepted
            logging.info(f"[AUTH] Charger {self.id} not restricted. {id_tag} auto-authorized")

        return call_result.AuthorizePayload(
            id_tag_info={'status': status}
        )

    @on(Action.StartTransaction)
    async def on_start_transaction(self, connector_id, id_tag, meter_start, timestamp, **kwargs):
        """Handle StartTransaction with quota checking."""
        # Check quota before allowing transaction
        can_charge, reason = self.quota_manager.can_start_transaction(id_tag)
        
        if not can_charge and self.id == "LIVOLTEK":
            logging.warning(f'[TRANSACTION] Start DENIED - Station: {self.id}, RFID: {id_tag}, Reason: {reason}')
            return call_result.StartTransactionPayload(
                transaction_id=0,  # Invalid transaction ID
                id_tag_info={'status': AuthorizationStatus.invalid}
            )
        
        transaction_id = int(time.time())  # Simple transaction ID generation
        meter_start_kwh = self.convert_to_kwh(meter_start)
        
        # Record transaction start
        self.quota_manager.start_transaction(transaction_id, id_tag, meter_start_kwh)
        self.api_sender.metrics.start_transaction(transaction_id)
        
        user_info = self.quota_manager.get_user_info(id_tag)
        user_name = user_info['full_name'] if user_info else 'Unknown'
        
        logging.info(f'[TRANSACTION] Start APPROVED - Station: {self.id}, Connector: {connector_id}, User: {user_name} ({id_tag}), Initial Meter: {meter_start_kwh:.3f}kWh, Transaction ID: {transaction_id}')
        
        if user_info and user_info['remaining_kwh'] is not None:
            logging.info(f'[QUOTA] Available quota for {id_tag}: {user_info["remaining_kwh"]:.3f}kWh')
        
        return call_result.StartTransactionPayload(
            transaction_id=transaction_id,
            id_tag_info={'status': AuthorizationStatus.accepted}
        )

    @on(Action.StopTransaction)
    async def on_stop_transaction(self, meter_stop, timestamp, transaction_id, **kwargs):
        """Handle StopTransaction with quota update."""
        reason = kwargs.get('reason', None)
        was_successful = reason not in ['Error', 'EVDisconnected', 'DeAuthorized', 'EmergencyStop']
        
        meter_stop_kwh = self.convert_to_kwh(meter_stop)
        
        # Update quota usage
        self.quota_manager.end_transaction(transaction_id, meter_stop_kwh)
        self.api_sender.metrics.end_transaction(transaction_id, was_successful)
        
        logging.info(f'[TRANSACTION] Stop completed - Station: {self.id}, Transaction ID: {transaction_id}, Final Meter: {meter_stop_kwh:.3f}kWh, Success: {was_successful}')
        
        return call_result.StopTransactionPayload(
            id_tag_info={'status': AuthorizationStatus.accepted}
        )

    @on(Action.SecurityEventNotification)
    async def on_security_event_notification(self, type: str, timestamp: str, **kwargs):
        """Handle security event notifications from Charge Point."""
        logging.info(f'[SECURITY] Event from {self.id} - Type: {type}, Time: {timestamp}')
        if kwargs:
            logging.info(f'[SECURITY] Additional info: {kwargs}')
        return call_result.SecurityEventNotificationPayload()

    @on(Action.StatusNotification)
    async def on_status_notification(self, connector_id: int, error_code: str, status: str, **kwargs):
        """Handle StatusNotification with state transition tracking."""
        old_state = self.current_state
        self.current_state = status
        self.api_sender.metrics.record_state_transition(old_state, status)
        logging.info(f'[STATUS] Station: {self.id}, Connector: {connector_id}, Status: {status}, Error: {error_code}')
        return call_result.StatusNotificationPayload()

class CentralSystem:
    def __init__(self, port=9000, api_url=None, api_key=None, csv_path="users1.csv"):
        self.chargers = {}
        self.port = port
        self.meter_formatter = MeterValueFormatter()
        self.api_sender = ApiSender(api_url, api_key)
        self.quota_manager = QuotaManager(csv_path)

    def configure_api(self, api_url: str, api_key: str = None):
        """Configure the API endpoint and key."""
        self.api_sender.configure(api_url, api_key)

    async def on_connect(self, websocket, path):
        """Handle incoming WebSocket connections."""
        try:
            charge_point_id = path.strip("/")
            
            cp = ChargePoint(charge_point_id, websocket, self.meter_formatter, self.api_sender, self.quota_manager)
            self.chargers[charge_point_id] = cp
            
            # Add connection metrics
            self.api_sender.metrics.connection_start_time = datetime.now(timezone.utc)
            self.api_sender.metrics.last_connection_time = datetime.now(timezone.utc)
            
            logging.info(f'[CONNECT] Charger {charge_point_id} connected')
            
            await cp.start()

            # Wait for charger to finish BootNotification and be ready
            await asyncio.sleep(2)

            # Request ALL configuration keys
            request = call.GetConfigurationPayload()

            try:
                response = await cp.send_call(request)
                logging.info(f"[CONFIG] Received ALL configuration keys from {charge_point_id}:")
                for item in response.configuration_key:
                    logging.info(f"[CONFIG] {item.key}: {item.value} (ReadOnly={item.readonly})")
                if response.unknown_key:
                    logging.warning(f"[CONFIG] Unknown keys (unrecognized by charger): {response.unknown_key}")
            except Exception as e:
                logging.error(f"[CONFIG] Failed to get configuration: {str(e)}")

        except Exception as e:
            logging.error(f'Error on connection: {e}')
        finally:
            if charge_point_id in self.chargers:
                # Add disconnection metrics
                self.api_sender.metrics.connection_drops += 1
                del self.chargers[charge_point_id]
                logging.info(f'[CONNECT] Charger {charge_point_id} disconnected')

    async def start(self):
        """Start the OCPP server."""
        server = await serve(
            self.on_connect,
            "0.0.0.0",
            self.port,
            subprotocols=["ocpp1.6"],
            ping_interval=None,
            ping_timeout=None
        )
        logging.info(f'OCPP Server started on port {self.port}')
        await server.wait_closed()

    def get_quota_status(self, id_tag=None):
        """Get quota status for a user or all users."""
        if id_tag:
            return self.quota_manager.get_user_info(id_tag)
        else:
            status = {}
            for tag in self.quota_manager.users.keys():
                status[tag] = self.quota_manager.get_user_info(tag)
            return status

def main():
    try:
        logging.info("Starting Central System with Quota Management...")
        central_system = CentralSystem(
            api_url='http://144.122.166.37:3005/api/readings/',
            api_key='None',
            csv_path='users1.csv'
        )
        asyncio.run(central_system.start())
    except KeyboardInterrupt:
        logging.info("Server stopped by user")
    except Exception as e:
        logging.error(f"Unexpected error: {e}")

if __name__ == "__main__":
    main()