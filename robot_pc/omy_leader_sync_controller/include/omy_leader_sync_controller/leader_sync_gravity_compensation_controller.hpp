// Copyright 2024 ROBOTIS CO., LTD.
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

#ifndef OMY_LEADER_SYNC_CONTROLLER__LEADER_SYNC_GRAVITY_COMPENSATION_CONTROLLER_HPP_
#define OMY_LEADER_SYNC_CONTROLLER__LEADER_SYNC_GRAVITY_COMPENSATION_CONTROLLER_HPP_

#include <atomic>
#include <functional>
#include <memory>
#include <string>
#include <vector>

#include "omy_leader_sync_controller/visibility_control.h"

#include "controller_interface/controller_interface.hpp"
#include "hardware_interface/types/hardware_interface_type_values.hpp"
#include "rclcpp/rclcpp.hpp"
#include "rclcpp_lifecycle/state.hpp"
#include "sensor_msgs/msg/joint_state.hpp"
#include "std_msgs/msg/bool.hpp"

#include <kdl/frames.hpp>
#include <kdl/jntarray.hpp>
#include <kdl/tree.hpp>
#include <kdl/treeidsolver_recursive_newton_euler.hpp>
#include <kdl_parser/kdl_parser.hpp>
#include <omy_leader_sync_controller/leader_sync_controller_parameters.hpp>
#include <realtime_tools/realtime_buffer.hpp>
#include <realtime_tools/realtime_publisher.hpp>

namespace omy_leader_sync_controller
{

enum class SyncState
{
  DISABLED,
  MOVING,
  SETTLING,
  HOLDING_FOR_NUDGE,
  RAMP_DOWN,
  ZERO_TORQUE
};

class LeaderSyncGravityCompensationController : public controller_interface::ControllerInterface
{
public:
  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  LeaderSyncGravityCompensationController();

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::InterfaceConfiguration command_interface_configuration() const override;

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::InterfaceConfiguration state_interface_configuration() const override;

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::return_type update(
    const rclcpp::Time & time, const rclcpp::Duration & period) override;

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::CallbackReturn on_init() override;

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::CallbackReturn on_configure(
    const rclcpp_lifecycle::State & previous_state) override;

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::CallbackReturn on_activate(
    const rclcpp_lifecycle::State & previous_state) override;

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::CallbackReturn on_deactivate(
    const rclcpp_lifecycle::State & previous_state) override;

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::CallbackReturn on_cleanup(
    const rclcpp_lifecycle::State & previous_state) override;

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::CallbackReturn on_error(
    const rclcpp_lifecycle::State & previous_state) override;

  OMY_LEADER_SYNC_CONTROLLER_PUBLIC
  controller_interface::CallbackReturn on_shutdown(
    const rclcpp_lifecycle::State & previous_state) override;

protected:
  std::string formatVector(const std::vector<double> & vec);

  // Parameters
  std::shared_ptr<ParamListener> param_listener_;
  Params params_;

  // KDL
  KDL::Tree tree_;
  KDL::JntArray q_ddot_;
  KDL::WrenchMap f_ext_;

  // State
  bool dither_switch_;

  // Interfaces
  std::vector<std::string> state_interface_types_ = {
    hardware_interface::HW_IF_POSITION,
    hardware_interface::HW_IF_VELOCITY,
  };
  std::vector<std::string> command_interface_types_ = {
    hardware_interface::HW_IF_EFFORT
  };

  // Storing command joint names for interfaces
  std::vector<std::string> command_joint_names_;

  template<typename T>
  using InterfaceReferences = std::vector<std::vector<std::reference_wrapper<T>>>;

  InterfaceReferences<hardware_interface::LoanedCommandInterface> joint_command_interface_;
  InterfaceReferences<hardware_interface::LoanedStateInterface> joint_state_interface_;

  std::vector<std::string> joint_names_;
  size_t n_joints_ = 0;

  std::vector<double> joint_positions_;
  std::vector<double> joint_velocities_;
  std::vector<double> raw_joint_velocities_;
  std::vector<double> filtered_raw_velocities_;
  std::vector<double> previous_velocities_;
  std::vector<double> tmp_positions_;

  // Startup pose sync state
  std::vector<double> start_positions_;
  std::vector<double> hold_reference_;
  std::vector<double> integral_err_;
  SyncState sync_state_ = SyncState::DISABLED;
  bool sync_initialized_ = false;
  bool sync_ready_published_ = false;
  bool sync_ready_pending_publish_ = false;
  bool nudge_published_ = false;
  bool nudge_pending_publish_ = false;
  bool torque_released_published_ = false;
  bool torque_released_pending_publish_ = false;
  double sync_elapsed_ = 0.0;
  double effective_duration_ = 1.5;
  double hold_elapsed_ = 0.0;
  double settle_elapsed_ = 0.0;
  double nudge_elapsed_ = 0.0;
  double ramp_elapsed_ = 0.0;

  rclcpp::Publisher<std_msgs::msg::Bool>::SharedPtr sync_ready_pub_;
  std::shared_ptr<realtime_tools::RealtimePublisher<std_msgs::msg::Bool>> realtime_sync_ready_pub_;
  rclcpp::Publisher<std_msgs::msg::Bool>::SharedPtr nudge_pub_;
  std::shared_ptr<realtime_tools::RealtimePublisher<std_msgs::msg::Bool>> realtime_nudge_pub_;
  rclcpp::Publisher<std_msgs::msg::Bool>::SharedPtr torque_released_pub_;
  std::shared_ptr<realtime_tools::RealtimePublisher<std_msgs::msg::Bool>>
  realtime_torque_released_pub_;
  rclcpp::Subscription<std_msgs::msg::Bool>::SharedPtr release_sync_sub_;
  std::atomic<bool> release_sync_received_{false};

  // Stock follower sync on collision flag
  rclcpp::Subscription<sensor_msgs::msg::JointState>::SharedPtr follower_joint_state_sub_;
  rclcpp::Subscription<std_msgs::msg::Bool>::SharedPtr collision_flag_sub_;
  realtime_tools::RealtimeBuffer<bool> collision_flag_buffer_;
  bool joint_index_initialized_ = false;
  std::vector<int> joint_name_to_index_;
  realtime_tools::RealtimeBuffer<std::vector<double>> follower_joint_positions_buffer_;
  std::atomic<bool> has_follower_data_{false};
};

}  // namespace omy_leader_sync_controller

#endif  // OMY_LEADER_SYNC_CONTROLLER__LEADER_SYNC_GRAVITY_COMPENSATION_CONTROLLER_HPP_
